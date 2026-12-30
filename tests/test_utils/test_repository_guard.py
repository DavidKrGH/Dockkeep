"""Tests for the guard that keeps Rclone from overwriting Restic repositories."""

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path

import pytest

from src.core.subprocesses import CommandResult, StreamedCommandResult
from src.utils import repository_guard

TARGET = "nas:backup/repo"
ENV = {"RESTIC_PASSWORD": "secret"}


class FakeCommands:
    """Answers the probe commands and records what was called."""

    def __init__(self) -> None:
        self.listing: CommandResult | Exception = CommandResult(0, "", "")
        self.target_config: bytes | None = None
        self.ids: dict[str, str] = {}
        self.restic_exit_code = 12
        self.calls: list[list[str]] = []

    async def run_command(self, argv: list[str], **_: object) -> CommandResult:
        self.calls.append(argv)
        if argv[0] == "rclone":
            if isinstance(self.listing, Exception):
                raise self.listing
            return self.listing
        repository_id = self.ids.get(argv[2])
        if repository_id is None:
            return CommandResult(self.restic_exit_code, "", "restic failed")
        return CommandResult(0, json.dumps({"id": repository_id}), "")

    async def stream_command(
        self, argv: list[str], *, on_stdout: Callable[[bytes], None], **_: object
    ) -> StreamedCommandResult:
        self.calls.append(argv)
        if self.target_config is None:
            return StreamedCommandResult(1, "", "connection lost", False, False)
        on_stdout(self.target_config)
        return StreamedCommandResult(0, "", "", False, False)


@pytest.fixture()
def commands(monkeypatch: pytest.MonkeyPatch) -> FakeCommands:
    fake = FakeCommands()
    monkeypatch.setattr(repository_guard, "run_command", fake.run_command)
    monkeypatch.setattr(repository_guard, "stream_command", fake.stream_command)
    return fake


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    (path / "keys").mkdir(parents=True)
    (path / "config").write_bytes(b"\x00source\xff")
    return path


@pytest.fixture()
def plain(tmp_path: Path) -> Path:
    path = tmp_path / "plain"
    path.mkdir()
    (path / "config").write_text("an ordinary file", encoding="utf-8")
    return path


def is_safe(
    source: Path | str,
    *,
    target: str = TARGET,
    sync_delete: bool = True,
    env: dict[str, str] | None = None,
) -> bool:
    return asyncio.run(
        repository_guard.async_target_is_safe(
            str(source),
            target,
            sync_delete=sync_delete,
            restic_env=env,
            timeout=5,
            log=logging.getLogger("test"),
        )
    )


def listing(*entries: str) -> CommandResult:
    return CommandResult(0, "".join(f"{entry}\n" for entry in entries), "")


REPO_LISTING = listing("config", "data/", "index/", "keys/", "snapshots/")


@pytest.mark.parametrize(
    "result",
    [
        CommandResult(3, "", "directory not found"),
        listing(),
        listing("data/", "keys/"),
    ],
    ids=["missing", "empty", "interrupted-first-upload"],
)
def test_repository_may_fill_target_without_config(
    commands: FakeCommands, repo: Path, result: CommandResult
) -> None:
    commands.listing = result
    assert is_safe(repo)


def test_same_config_bytes_need_no_password(commands: FakeCommands, repo: Path) -> None:
    commands.listing = REPO_LISTING
    commands.target_config = b"\x00source\xff"
    assert is_safe(repo)
    assert all(call[0] == "rclone" for call in commands.calls)


@pytest.mark.parametrize("sync_delete", [True, False])
def test_different_repository_is_refused(
    commands: FakeCommands,
    repo: Path,
    caplog: pytest.LogCaptureFixture,
    sync_delete: bool,
) -> None:
    commands.listing = REPO_LISTING
    commands.target_config = b"other"
    commands.ids = {str(repo): "aaa", f"rclone:{TARGET}": "bbb"}
    assert not is_safe(repo, sync_delete=sync_delete, env=ENV)
    assert "different Restic repository" in caplog.text


def test_differing_config_without_password_is_refused_as_unconfirmed(
    commands: FakeCommands, repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    commands.listing = REPO_LISTING
    commands.target_config = b"other"
    assert not is_safe(repo)
    assert "could not confirm" in caplog.text
    assert "different Restic repository" not in caplog.text


def test_upgraded_repository_is_recognised_by_id(commands: FakeCommands, repo: Path) -> None:
    commands.listing = REPO_LISTING
    commands.target_config = b"before upgrade"
    commands.ids = {str(repo): "aaa", f"rclone:{TARGET}": "aaa"}
    assert is_safe(repo, env=ENV)


def test_target_with_other_password_is_refused(commands: FakeCommands, repo: Path) -> None:
    commands.listing = REPO_LISTING
    commands.target_config = b"other"
    commands.ids = {str(repo): "aaa"}
    assert not is_safe(repo, env=ENV)


def test_restic_failure_is_not_reported_as_different_repository(
    commands: FakeCommands, repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    commands.listing = REPO_LISTING
    commands.target_config = b"other"
    commands.ids = {str(repo): "aaa"}
    commands.restic_exit_code = 1
    assert not is_safe(repo, env=ENV)
    assert "could not confirm" in caplog.text


@pytest.mark.parametrize(
    "result", [CommandResult(1, "", "no route to host"), TimeoutError(), FileNotFoundError()]
)
def test_unverifiable_target_is_refused_for_repository(
    commands: FakeCommands, repo: Path, result: CommandResult | Exception
) -> None:
    commands.listing = result
    assert not is_safe(repo)


def test_unreadable_target_config_is_refused(commands: FakeCommands, repo: Path) -> None:
    commands.listing = REPO_LISTING
    assert not is_safe(repo)


def test_plain_sync_refuses_repository_target(commands: FakeCommands, plain: Path) -> None:
    commands.listing = REPO_LISTING
    assert not is_safe(plain)


@pytest.mark.parametrize(
    "result", [listing("config", "photos/"), listing(), CommandResult(1, "", "boom")]
)
def test_plain_sync_is_otherwise_unchanged(
    commands: FakeCommands, plain: Path, result: CommandResult
) -> None:
    commands.listing = result
    assert is_safe(plain)


@pytest.mark.parametrize("source", ["plain", "remote"])
def test_plain_copy_is_not_probed(commands: FakeCommands, plain: Path, source: str) -> None:
    assert is_safe(plain if source == "plain" else "other:path", sync_delete=False)
    assert commands.calls == []


@pytest.mark.parametrize(
    ("target", "expected"),
    [("nas:", "nas:config"), ("nas:a/", "nas:a/config"), ("nas:a", "nas:a/config")],
)
def test_target_config_path(commands: FakeCommands, repo: Path, target: str, expected: str) -> None:
    commands.listing = REPO_LISTING
    commands.target_config = b"\x00source\xff"
    assert is_safe(repo, target=target)
    assert commands.calls[-1][-1] == expected
