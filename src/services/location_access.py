"""How a stored or configured repository location is opened.

One place decides which passwords are tried at a location, in which order, and
whether Restic may write a lock there. Refresh, browsing, and restore all use it.
"""

import hashlib
import logging
import os
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TypedDict, TypeVar

from ..core.repository_locations import (
    ConfiguredLocation,
    LocationRole,
    LocationUser,
    configured_locations,
    is_rclone_repository,
    location_key,
)
from ..models.resolved_config import (
    ResolvedAppConfig,
    ResolvedBackupConfig,
    ResolvedCredentials,
    ResolvedTimeoutsConfig,
)
from .config import ConfigService
from .errors import NotFoundServiceError, ServiceError
from .repository_artifact_store import RepositoryArtifactStore

logger = logging.getLogger(__name__)

T = TypeVar("T")

RESTIC_WRONG_PASSWORD = 12

# Identity shown in run history and logs when no configured task belongs to a
# location. The name is reserved in config validation, so it cannot collide.
ADHOC_JOB_NAME = "__dockkeep_adhoc_restore__"

# Marks the reference a user set for one location among the password candidates.
# Candidates from jobs use "<job>.<backup>", which always contains a dot.
_LOCATION_REFERENCE = "location"


class CredentialMode(StrEnum):
    """The ways to provide a password, the same ones jobs offer."""

    PASSWORD_ENV = "password_env"
    PASSWORD_FILE = "password_file"
    PASSWORD = "password"


@dataclass(frozen=True)
class CredentialInput:
    """The submitted password field together with what it was filled with."""

    mode: str
    value: str = field(repr=False)
    initial_mode: str
    initial_value: str = field(repr=False)

    def entered_credentials(self) -> ResolvedCredentials | None:
        """Return the credentials the user entered, or None for an unchanged field."""
        if self.mode == self.initial_mode and self.value == self.initial_value:
            return None
        try:
            mode = CredentialMode(self.mode)
        except ValueError as exc:
            raise ServiceError("invalid_parameter", "Unknown password type", 400) from exc
        if not self.value:
            raise ServiceError(
                "invalid_parameter",
                "The password field was changed but is empty. Enter a value, or reload the "
                "page to use the passwords from the configuration.",
                400,
            )
        if mode is CredentialMode.PASSWORD:
            return ResolvedCredentials(password=self.value)
        if mode is CredentialMode.PASSWORD_ENV:
            return _env_credentials(self.value, required=True)
        return _file_credentials(self.value)


@dataclass(frozen=True)
class PasswordCandidate:
    """One password that may open a location.

    Attributes:
        credentials: The password or the reference to it.
        origin: Where it comes from, for display.
        reference: Stable name to remember which candidate worked. None for a
            password entered for a single request.
    """

    credentials: ResolvedCredentials = field(repr=False)
    origin: str
    reference: str | None

    @property
    def is_usable(self) -> bool:
        """Whether there is a password to try.

        Restic reports a missing or unreadable password file like any other failure,
        not as a wrong password, so such a candidate would keep the next one from being tried.
        """
        if self.credentials.password is not None:
            return True
        password_file = self.credentials.password_file
        return password_file is not None and _is_readable_file(password_file)


class CredentialFieldView(TypedDict):
    """Everything the password field shows. Never contains a password."""

    mode: str
    value: str
    origin: str | None
    from_job: bool
    hint: str | None
    can_reset: bool


@dataclass(frozen=True)
class LocationAccess:
    """How to open one location, resolved from configuration and stored state.

    Attributes:
        key: Canonical location key.
        repository: Repository string for Restic.
        location_id: Stored ID, or None if the location was never read.
        users: Configured tasks using the location.
        job: Job name for run history and logs.
        name: Task name for run history and logs.
        candidates: Passwords in the order they are tried.
        is_entered: Whether the only candidate was entered by the user.
        was_rejected: Whether no candidate opened the location at the last read.
        no_lock: Whether Restic must not write a lock at the location.
        restore_timeout: Time limit for a restore, None for no limit.
    """

    key: str
    repository: str
    location_id: str | None
    users: tuple[LocationUser, ...]
    job: str
    name: str
    candidates: tuple[PasswordCandidate, ...]
    is_entered: bool
    was_rejected: bool
    no_lock: bool
    restore_timeout: int | None

    @property
    def is_backup_repository(self) -> bool:
        return any(user.role is LocationRole.BACKUP for user in self.users)

    @property
    def needs_password(self) -> bool:
        """Whether the location cannot be opened before the user provides a password."""
        return self.was_rejected or not any(item.is_usable for item in self.candidates)

    def backup_config(self, candidate: PasswordCandidate) -> ResolvedBackupConfig:
        """Build the config to read this location. It never enters the configuration."""
        return ResolvedBackupConfig(
            repository=self.repository,
            credentials=candidate.credentials,
            timeouts=ResolvedTimeoutsConfig(backup_timeout=self.restore_timeout),
        )

    async def open(
        self,
        attempt: Callable[[PasswordCandidate], Awaitable[T]],
        is_wrong_password: Callable[[T], bool],
    ) -> tuple[PasswordCandidate, T]:
        """Run ``attempt`` with one candidate after the other until a password fits.

        Only a wrong password leads to the next candidate. Any other failure is
        the result, because a further password would not help.

        Raises:
            ServiceError: If there is no usable password or none of them fits.
        """
        usable = [candidate for candidate in self.candidates if candidate.is_usable]
        for candidate in usable:
            result = await attempt(candidate)
            if not is_wrong_password(result):
                return candidate, result
            logger.info("Password from %s does not open %s", candidate.origin, self.repository)
        if self.is_entered:
            raise ServiceError(
                "wrong_password", "The password you entered does not open this repository.", 409
            )
        if usable:
            raise ServiceError(
                "wrong_password",
                f"None of the known passwords opens {self.repository}. Tried: "
                f"{', '.join(candidate.origin for candidate in usable)}. "
                "Enter the password for this location.",
                409,
            )
        raise ServiceError("no_credentials", _missing_password_message(self.candidates), 409)

    def credential_field(self) -> CredentialFieldView:
        """Describe the password field: filled from the best candidate, or empty."""
        can_reset = any(item.reference == _LOCATION_REFERENCE for item in self.candidates)
        shown = next(
            (item for item in self.candidates if item.is_usable),
            self.candidates[0] if self.candidates else None,
        )
        if shown is None or self.was_rejected:
            return {
                "mode": CredentialMode.PASSWORD_ENV.value,
                "value": "",
                "origin": None,
                "from_job": False,
                "hint": (
                    "None of the known passwords opened this location when it was last read."
                    if shown is not None
                    else "The configuration has no password for this location."
                ),
                "can_reset": can_reset,
            }
        credentials = shown.credentials
        if credentials.password_env is not None:
            mode, value = CredentialMode.PASSWORD_ENV, credentials.password_env
        elif credentials.password_file is not None:
            mode, value = CredentialMode.PASSWORD_FILE, credentials.password_file
        else:
            # Der Wert selbst darf den Server nie verlassen: Die Oberflaeche hat keine Anmeldung.
            mode, value = CredentialMode.PASSWORD, ""
        return {
            "mode": mode.value,
            "value": value,
            "origin": shown.origin,
            "from_job": shown.reference != _LOCATION_REFERENCE,
            "hint": None if shown.is_usable else _missing_password_message((shown,)),
            "can_reset": can_reset,
        }


class LocationAccessService:
    """Resolves locations to the passwords and limits that apply to them."""

    def __init__(
        self, config_service: ConfigService, store: RepositoryArtifactStore | None
    ) -> None:
        self._config_service = config_service
        self._store = store

    def for_location(
        self, location_id: str, entered: CredentialInput | None = None
    ) -> LocationAccess:
        """Resolve a stored location.

        Raises:
            NotFoundServiceError: If the location is unknown.
        """
        stored = self._store.find_location(location_id) if self._store is not None else None
        if stored is None:
            raise NotFoundServiceError(f"Location not found: {location_id}")
        config = self._config_service.load_active_config()
        return self._access(
            config, configured_locations(config), str(stored["repository_location_key"]), entered
        )

    def for_unread_location(
        self, token: str, entered: CredentialInput | None = None
    ) -> LocationAccess:
        """Resolve a configured location that has no stored ID yet.

        The token only ever selects among locations of the active configuration.
        """
        config = self._config_service.load_active_config()
        configured = configured_locations(config)
        for key, location in configured.items():
            if unread_location_token(key) == token and self._is_repository(location):
                return self._access(config, configured, key, entered)
        raise NotFoundServiceError("Repository location is not part of the configuration")

    def for_rclone_target(
        self, job_name: str, task_name: str, *, config: ResolvedAppConfig | None = None
    ) -> LocationAccess | None:
        """Resolve the target of an Rclone task, None if it holds ordinary files."""
        for access in self.locations(config=config).values():
            if LocationUser(LocationRole.RCLONE_TARGET, job_name, task_name) in access.users:
                return access
        return None

    def readable_locations(self) -> list[LocationAccess]:
        """Return each location in use that is a repository, exactly once.

        A location counts as a repository if a backup leads to it or if one was
        read there before.
        """
        return list(self.locations().values())

    def locations(
        self, stored_keys: Iterable[str] = (), *, config: ResolvedAppConfig | None = None
    ) -> dict[str, LocationAccess]:
        """Map the readable locations and those in ``stored_keys``, keyed by location key."""
        if config is None:
            config = self._config_service.load_active_config()
        configured = configured_locations(config)
        readable = [key for key, location in configured.items() if self._is_repository(location)]
        return {
            key: self._access(config, configured, key, None)
            for key in dict.fromkeys([*readable, *stored_keys])
        }

    def last_read_at(self, key: str) -> str | None:
        value = self._state(key).get("last_read_at")
        return value if isinstance(value, str) else None

    def remember_accepted(self, access: LocationAccess, candidate: PasswordCandidate) -> None:
        """Remember which password opened a location, never the password itself."""
        if self._store is None:
            return
        state = self._state(access.key)
        if candidate.reference is not None:
            changes: dict[str, object] = {"matched": candidate.reference, "rejected": None}
        elif candidate.credentials.password_env or candidate.credentials.password_file:
            changes = {
                "matched": _LOCATION_REFERENCE,
                "rejected": None,
                "password_env": candidate.credentials.password_env,
                "password_file": candidate.credentials.password_file,
            }
        else:
            return
        if any(state.get(name) != value for name, value in changes.items()):
            self._store.update_location_state(access.key, **changes)

    def remember_rejected(self, access: LocationAccess) -> None:
        """Remember that no known password opened a location."""
        if self._store is not None and not access.is_entered:
            self._store.update_location_state(access.key, matched=None, rejected=True)

    def reset_reference(self, location_id: str) -> None:
        """Forget the variable or file set for a location."""
        access = self.for_location(location_id)
        if self._store is not None:
            self._store.update_location_state(
                access.key, matched=None, rejected=None, password_env=None, password_file=None
            )

    def _access(
        self,
        config: ResolvedAppConfig,
        configured: dict[str, ConfiguredLocation],
        key: str,
        entered: CredentialInput | None,
    ) -> LocationAccess:
        location = configured.get(key)
        stored = self._resolve(key)
        state = self._state(key)
        users = location.users if location is not None else ()
        backups = location.backups if location is not None else ()
        if not backups and stored is not None:
            backups = self._donor_backups(configured, str(stored["repository_id"]))
        entered_credentials = entered.entered_credentials() if entered is not None else None
        candidates = (
            (PasswordCandidate(entered_credentials, "your entry", None),)
            if entered_credentials is not None
            else _password_candidates(config, backups, state)
        )
        repository = (
            location.repository
            if location is not None
            else str(stored["display_repository"] if stored is not None else key)
        )
        location_id = str(stored["location_id"]) if stored is not None else None
        job, name = _identity(users, backups, location_id)
        only_backups = bool(users) and all(user.role is LocationRole.BACKUP for user in users)
        return LocationAccess(
            key=key,
            repository=repository,
            location_id=location_id,
            users=users,
            job=job,
            name=name,
            candidates=candidates,
            is_entered=entered_credentials is not None,
            was_rejected=state.get("rejected") is True,
            no_lock=is_rclone_repository(repository)
            and (not only_backups or entered_credentials is not None),
            restore_timeout=_restore_timeout(config, users, backups),
        )

    def _donor_backups(
        self, configured: dict[str, ConfiguredLocation], repository_id: str
    ) -> tuple[tuple[str, str], ...]:
        """Backups of other locations that were read as the same repository."""
        donors: set[tuple[str, str]] = set()
        for key, location in configured.items():
            stored = self._resolve(key)
            if stored is not None and stored["repository_id"] == repository_id:
                donors.update(location.backups)
        return tuple(sorted(donors))

    def _is_repository(self, location: ConfiguredLocation) -> bool:
        # Pending v1.2.0 aliases need a way to be refreshed even without a donor.
        return bool(location.backups) or (
            self._store is not None and self._store.requires_existing_repository(location.key)
        )

    def _resolve(self, key: str) -> dict[str, object] | None:
        return self._store.resolve_location(key) if self._store is not None else None

    def _state(self, key: str) -> dict[str, object]:
        return self._store.location_state(key) if self._store is not None else {}


def access_for_backup(job: str, name: str, backup: ResolvedBackupConfig) -> LocationAccess:
    """Open the repository of a configured backup with that backup's own password."""
    return LocationAccess(
        key=location_key(backup.repository),
        repository=backup.repository,
        location_id=None,
        users=(LocationUser(LocationRole.BACKUP, job, name),),
        job=job,
        name=name,
        candidates=(PasswordCandidate(backup.credentials, f"{job}: {name}", f"{job}.{name}"),),
        is_entered=False,
        was_rejected=False,
        no_lock=False,
        restore_timeout=backup.timeouts.backup_timeout,
    )


def unread_location_token(key: str) -> str:
    """Return the URL-safe name of a location that has no stored ID yet."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _password_candidates(
    config: ResolvedAppConfig, backups: tuple[tuple[str, str], ...], state: dict[str, object]
) -> tuple[PasswordCandidate, ...]:
    """Reference set for the location first, then the backups, without duplicates.

    The candidate that fitted last time moves to the front, so a location with
    several passwords does not start every request with a wrong one.
    """
    candidates: list[PasswordCandidate] = []
    password_env, password_file = state.get("password_env"), state.get("password_file")
    if isinstance(password_env, str):
        candidates.append(
            PasswordCandidate(
                _env_credentials(password_env, required=False),
                "set for this location",
                _LOCATION_REFERENCE,
            )
        )
    elif isinstance(password_file, str):
        candidates.append(
            PasswordCandidate(
                ResolvedCredentials(password_file=password_file),
                "set for this location",
                _LOCATION_REFERENCE,
            )
        )
    for job, name in backups:
        credentials = config.jobs[job].backup[name].credentials
        candidates.append(PasswordCandidate(credentials, f"{job}: {name}", f"{job}.{name}"))

    unique: dict[tuple[str | None, ...], PasswordCandidate] = {}
    for candidate in candidates:
        credentials = candidate.credentials
        identity: tuple[str | None, ...] = (credentials.password, credentials.password_file)
        if not candidate.is_usable:
            identity = (*identity, credentials.password_env)
        unique.setdefault(identity, candidate)
    matched = state.get("matched")
    return tuple(sorted(unique.values(), key=lambda item: item.reference != matched))


def _identity(
    users: tuple[LocationUser, ...],
    backups: tuple[tuple[str, str], ...],
    location_id: str | None,
) -> tuple[str, str]:
    for role in (LocationRole.BACKUP, LocationRole.RCLONE_TARGET, LocationRole.RCLONE_SOURCE):
        for user in users:
            if user.role is role:
                return user.job, user.name
    if backups:
        return backups[0]
    return ADHOC_JOB_NAME, location_id or ADHOC_JOB_NAME


def _restore_timeout(
    config: ResolvedAppConfig,
    users: tuple[LocationUser, ...],
    backups: tuple[tuple[str, str], ...],
) -> int | None:
    """Limit of the backup writing here, else of the Rclone tasks copying here."""
    own = [(user.job, user.name) for user in users if user.role is LocationRole.BACKUP]
    if not own and users:
        limits = [config.jobs[user.job].rclone[user.name].timeouts.rclone_timeout for user in users]
        return None if None in limits else max(limit for limit in limits if limit is not None)
    for job, name in own or backups:
        return config.jobs[job].backup[name].timeouts.backup_timeout
    return None


def _env_credentials(name: str, *, required: bool) -> ResolvedCredentials:
    password = os.environ.get(name) or None
    if password is None and required:
        raise ServiceError(
            "invalid_parameter", f"Environment variable {name} is not set or is empty", 400
        )
    return ResolvedCredentials(password=password, password_env=name)


def _file_credentials(value: str) -> ResolvedCredentials:
    if not Path(value).is_absolute():
        raise ServiceError(
            "invalid_parameter", f"password_file {value!r} must be an absolute path", 400
        )
    if not _is_readable_file(value):
        raise ServiceError(
            "invalid_parameter",
            f"password_file {value!r} does not exist, is not a file, or is not readable "
            "for Dockkeep",
            400,
        )
    return ResolvedCredentials(password_file=value)


def _is_readable_file(path: str) -> bool:
    """Whether Dockkeep can read the file; False also if its directory is not accessible.

    ``Path.is_file()`` raises PermissionError in the latter case.
    """
    return os.path.isfile(path) and os.access(path, os.R_OK)


def _missing_password_message(candidates: tuple[PasswordCandidate, ...]) -> str:
    names = [item.credentials.password_env for item in candidates if item.credentials.password_env]
    files = [
        item.credentials.password_file for item in candidates if item.credentials.password_file
    ]
    problems = []
    if names:
        problems.append(
            f"Environment variable {', '.join(names)} is not set. Set it for the container"
        )
    if files:
        problems.append(
            f"Password file {', '.join(files)} does not exist or is not readable. Fix that"
        )
    if problems:
        return f"{'. '.join(problems)}, or enter the password for this location."
    return (
        "No configured backup provides a password for this location. "
        "Enter the password for this location."
    )
