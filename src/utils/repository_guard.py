"""Guard against mirroring a Restic repository over a different one.

An Rclone task that mirrors a Restic repository must not write to a
target that holds a different repository. Otherwise a repository that
was re-created at the source path (for example because a volume was not mounted
while ``auto_init`` was on) would replace the only remaining good copy.

Restic writes the ``config`` file once, when a repository is created, and
Rclone copies it byte for byte. Identical files therefore prove that both sides
are the same repository, without needing a password. The file is only rewritten
by a repository format upgrade; in that case the repository IDs are compared.

A deleting sync is also refused when a backup of the same job writes its
repository to the source, but no repository is there. The volume is then not
mounted or the repository is damaged, and the sync would delete the good copy.
"""

import json
import logging
from pathlib import Path

from ..core.subprocesses import run_command, stream_command

_RCLONE_DIR_NOT_FOUND = 3
_RESTIC_WRONG_PASSWORD = 12
_MAX_CONFIG_BYTES = 64 * 1024


class RepositoryProbeError(Exception):
    """The content of a source or target could not be determined."""


class RepositoryPasswordError(RepositoryProbeError):
    """The repository exists, but the password does not open it."""


def is_local_repository(path: Path) -> bool:
    """Return whether a local directory has the layout of a Restic repository."""
    return (path / "config").is_file() and (path / "keys").is_dir()


async def async_target_is_safe(
    source: str,
    target: str,
    *,
    sync_delete: bool,
    restic_env: dict[str, str] | None,
    timeout: int | None,
    log: logging.Logger,
) -> bool:
    """Check that an Rclone task does not replace the good copy of a repository.

    Args:
        source: Rclone source, usually a local directory.
        target: Rclone target in ``remote:path`` form.
        sync_delete: Whether the task deletes extra files at the target.
        restic_env: Environment with the repository password if a backup of the
            same job writes to the source, else None. A source that such a
            backup writes to is expected to be a repository. The password is
            only used when the ``config`` files differ.
        timeout: Optional timeout in seconds for each probe command.
        log: Logger for the reason of a refusal.

    Returns:
        True if the task may run, False if it must be refused.
    """
    source_path = Path(source)
    try:
        source_is_repository = is_local_repository(source_path)
    except OSError as exc:
        log.error("Refusing rclone task, source is unreadable: %s (%s)", source, exc)
        return False

    if not source_is_repository:
        if sync_delete and restic_env is not None:
            log.error(
                "Refusing rclone sync_delete: a backup of this job writes its Restic "
                "repository to %s, but there is no complete repository at that path. "
                "Nothing was changed at the target %s. Check that the volume is mounted "
                "and the repository is not damaged. The target may be your only good copy.",
                source,
                target,
            )
            return False
        return True

    try:
        entries = await _list_target(target, timeout)
    except RepositoryProbeError as exc:
        log.error("Refusing rclone task, target could not be checked: %s (%s)", target, exc)
        return False

    if "config" not in entries:
        return True

    try:
        same = await _is_same_repository(source_path, target, restic_env, timeout)
    except (OSError, RepositoryProbeError) as exc:
        log.error(
            "Refusing rclone task: could not confirm that %s and %s are the same "
            "Restic repository: %s. Nothing was changed. Do not empty the target before "
            "you have checked it, it may be your only good copy.",
            source,
            target,
            exc,
        )
        return False
    if not same:
        log.error(
            "Refusing rclone task: target %s contains a different Restic repository than "
            "source %s. Nothing was changed. If the source was re-created by mistake, "
            "the target may be your only good copy. If the new repository is intended, "
            "use a new target, or empty this one yourself.",
            target,
            source,
        )
    return same


async def _list_target(target: str, timeout: int | None) -> set[str]:
    try:
        result = await run_command(["rclone", "lsf", "--max-depth", "1", target], timeout=timeout)
    except TimeoutError as exc:
        raise RepositoryProbeError(f"rclone lsf timed out after {timeout}s") from exc
    except OSError as exc:
        raise RepositoryProbeError(f"rclone could not be started: {exc}") from exc
    if result.returncode == _RCLONE_DIR_NOT_FOUND:
        return set()
    if result.returncode != 0:
        raise RepositoryProbeError(_failure("rclone lsf", result.returncode, result.stderr))
    return set(result.stdout.splitlines())


async def _is_same_repository(
    source: Path, target: str, restic_env: dict[str, str] | None, timeout: int | None
) -> bool:
    if (source / "config").read_bytes() == await _read_target_config(target, timeout):
        return True
    if restic_env is None:
        raise RepositoryProbeError(
            "their config files differ, and this job has no backup with the password "
            "to compare the repository IDs"
        )
    source_id = await _repository_id(str(source), restic_env, timeout)
    try:
        target_id = await _repository_id(f"rclone:{target}", restic_env, timeout)
    except RepositoryPasswordError:
        # Das Passwort der Quelle funktioniert, am Ziel passt es nicht: fremdes Repository.
        return False
    return source_id == target_id


async def _read_target_config(target: str, timeout: int | None) -> bytes:
    path = f"{target}config" if target.endswith((":", "/")) else f"{target}/config"
    chunks: list[bytes] = []
    try:
        result = await stream_command(
            ["rclone", "cat", "--count", str(_MAX_CONFIG_BYTES), path],
            on_stdout=chunks.append,
            timeout=timeout,
            capture_tail_bytes=4096,
        )
    except TimeoutError as exc:
        raise RepositoryProbeError(f"rclone cat timed out after {timeout}s") from exc
    except OSError as exc:
        raise RepositoryProbeError(f"rclone could not be started: {exc}") from exc
    if result.returncode != 0:
        raise RepositoryProbeError(_failure("rclone cat", result.returncode, result.stderr))
    return b"".join(chunks)


async def _repository_id(repository: str, env: dict[str, str], timeout: int | None) -> str:
    cmd = ["restic", "--repo", repository, "--no-lock", "cat", "config"]
    try:
        result = await run_command(cmd, env=env, timeout=timeout)
    except TimeoutError as exc:
        raise RepositoryProbeError(f"restic cat config timed out after {timeout}s") from exc
    except OSError as exc:
        raise RepositoryProbeError(f"restic could not be started: {exc}") from exc
    if result.returncode == _RESTIC_WRONG_PASSWORD:
        raise RepositoryPasswordError(f"wrong password for {repository}")
    if result.returncode != 0:
        raise RepositoryProbeError(_failure("restic cat config", result.returncode, result.stderr))
    try:
        repository_id = json.loads(result.stdout)["id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise RepositoryProbeError("restic returned no repository ID") from exc
    if not isinstance(repository_id, str) or not repository_id:
        raise RepositoryProbeError("restic returned no repository ID")
    return repository_id


def _failure(command: str, returncode: int, stderr: str) -> str:
    lines = stderr.strip().splitlines()
    detail = f": {lines[-1]}" if lines else ""
    return f"{command} failed with exit code {returncode}{detail}"
