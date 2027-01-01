"""Off-site copies end to end: configuration, services, routes, and pages.

Only the Restic process is replaced. ``FakeRestic`` holds repositories with
passwords and snapshots and records every command, so the tests see which
password was tried where and whether a lock could have been written.
"""

import asyncio
import errno
import json
import os
import re
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.core.job_runner import JobRunner
from src.core.subprocesses import CommandResult, StreamedCommandResult
from src.gui.app import create_app
from src.scheduler.cron import CronScheduler
from src.services.errors import ServiceError
from src.services.location_access import CredentialInput
from src.services.location_migration import LOCATION_STATE_META_PREFIX, MIGRATION_KEY

LOCAL = "/backups/App"
OFFSITE = "rclone:Dav:/R/App"
OFFSITE_KEY = OFFSITE
SECRET = "job-secret-value"

CONFIG = f"""
[jobs.App.backup.Main]
repository = "{LOCAL}"
sources = ["/data"]
password = "{SECRET}"

[jobs.App.rclone.Main]
source = "{LOCAL}"
target = "Dav:/R/App"

[jobs.Media.rclone.Up]
source = "/media"
target = "Dav:/Media"
"""


@dataclass
class Repo:
    snapshots: list[str]
    passwords: set[str] = field(default_factory=lambda: {SECRET})
    repository_id: str = "repo-id"
    error: str | None = None


@dataclass
class FakeRestic:
    repos: dict[str, Repo]
    calls: list[tuple[list[str], dict[str, str], int | None]] = field(default_factory=list)

    def _answer(self, argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
        repo = self.repos.get(argv[2])
        if repo is None:
            return 10, "", "repository does not exist"
        if repo.error is not None:
            return 1, "", repo.error
        password = env.get("RESTIC_PASSWORD")
        if password is None and "RESTIC_PASSWORD_FILE" in env:
            password = Path(env["RESTIC_PASSWORD_FILE"]).read_text(encoding="utf-8")
        if password not in repo.passwords:
            return 12, "", "wrong password or no key found"
        command = next(part for part in argv[3:] if not part.startswith("--"))
        if command == "cat":
            return 0, json.dumps({"id": repo.repository_id}), ""
        if command == "snapshots":
            items = [{"id": name * 8, "time": "2026-06-01T10:00:00Z"} for name in repo.snapshots]
            return 0, json.dumps(items), ""
        if command == "stats":
            return 0, json.dumps({"total_size": 5, "snapshots_count": len(repo.snapshots)}), ""
        if command == "ls":
            node = {"message_type": "node", "type": "file", "path": "/found.txt", "size": 1}
            return 0, '{"message_type": "snapshot"}\n' + json.dumps(node), ""
        return 0, "restored", ""

    async def run(
        self, argv: list[str], *, env: dict[str, str], timeout: int | None = None
    ) -> CommandResult:
        self.calls.append((argv, env, timeout))
        return CommandResult(*self._answer(argv, env))

    async def stream(self, argv: list[str], **kwargs: Any) -> StreamedCommandResult:
        self.calls.append((argv, kwargs["env"], kwargs["timeout"]))
        code, out, err = self._answer(argv, kwargs["env"])
        kwargs["on_stdout"](out.encode())
        kwargs["on_stderr"](err.encode())
        return StreamedCommandResult(code, out, err)

    def commands(self, repository: str) -> list[list[str]]:
        return [argv for argv, _env, _timeout in self.calls if argv[2] == repository]


@dataclass
class World:
    restic: FakeRestic
    client: TestClient
    root: Path

    @property
    def services(self) -> Any:
        return self.client.app.state.services  # type: ignore[attr-defined]

    def configure(self, text: str) -> None:
        (self.root / "config.toml").write_text(text, encoding="utf-8")

    def location(self, key: str) -> dict[str, Any] | None:
        return self.services.backup_artifact_store.resolve_location(key)

    def url(self, key: str = OFFSITE_KEY) -> str:
        location = self.location(key)
        assert location is not None
        return f"/repositories/locations/{location['location_id']}"

    def snapshots(self, key: str = OFFSITE_KEY) -> list[str]:
        location = self.location(key)
        assert location is not None
        artifacts = self.services.backup_artifact_store.list_present_artifacts(
            location["repository_id"], location_id=location["location_id"]
        )
        return sorted(str(item["backend_artifact_id"])[0] for item in artifacts)

    def refresh_page(self) -> None:
        response = self.client.post("/repositories/refresh", follow_redirects=False)
        assert response.status_code == 303

    def post(self, url: str, **data: str) -> Any:
        return self.client.post(url, data=data, headers={"HX-Request": "true"})


async def _stay_connected(_request: object) -> None:
    await asyncio.Event().wait()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    for name in ("LOG", "LOCK", "RESTORE"):
        path = tmp_path / name.lower()
        path.mkdir()
        monkeypatch.setenv(f"DK_{name}_DIR", str(path))
    for name in ("DK_STATS_TIMEOUT", "DK_BROWSE_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(CONFIG, encoding="utf-8")
    restic = FakeRestic({LOCAL: Repo(["a", "b"]), OFFSITE: Repo(["a"])})
    app = create_app(tmp_path / "config.toml", appdata_dir=tmp_path / "appdata")
    with (
        # Der TestClient blockiert den Event-Loop, wenn auf einen Abbruch gewartet wird.
        patch("src.gui.routers.restore._wait_for_disconnect", _stay_connected),
        patch("src.services.repositories.run_command", restic.run),
        patch("src.services.repository_browser.stream_command", restic.stream),
        patch("src.services.restore.stream_command", restic.stream),
    ):
        yield World(restic, TestClient(app), tmp_path)


def _entry(mode: str, value: str, initial_mode: str = "password", initial: str = "") -> Any:
    return {
        "credential_mode": mode,
        f"credential_{mode}": value,
        "credential_initial_mode": initial_mode,
        "credential_initial_value": initial,
    }


def test_refresh_reads_each_location_once_and_keeps_states_apart(world: World) -> None:
    world.refresh_page()

    assert world.snapshots("local:/backups/App") == ["a", "b"]
    assert world.snapshots() == ["a"]
    assert len(world.restic.commands(LOCAL)) == 3
    assert [argv[4:] for argv in world.restic.commands(OFFSITE)] == [
        ["cat", "config", "--json"],
        ["snapshots", "--json"],
    ]
    assert not world.restic.commands("rclone:Dav:/Media")
    page = world.client.get("/repositories").text
    assert "Backup &middot; App: Main" in page
    assert "Rclone source &middot; App: Main" in page
    assert "Rclone target &middot; App: Main" in page
    assert "Dav:/Media" not in page
    assert page.count("repository-summary-title") == 1


def test_unread_locations_have_their_own_card_until_they_are_read(world: World) -> None:
    page = world.client.get("/repositories").text
    assert page.count("repository-summary-title") == 2
    assert page.count("Not read yet") == 2
    assert "Password needed" not in page
    assert "Dav:/Media" not in page
    assert SECRET not in page

    urls = re.findall(r'hx-post="(/repositories/unread/\w+/refresh)"', page)
    for url in dict.fromkeys(urls):
        assert world.post(url).headers["HX-Redirect"] == "/repositories"
    assert world.snapshots() == ["a"]
    page = world.client.get("/repositories").text
    assert "Not read yet" not in page
    assert page.count("repository-summary-title") == 1


def test_read_repository_id_decides_the_card(world: World) -> None:
    world.restic.repos[OFFSITE].repository_id = "another-id"
    world.refresh_page()

    page = world.client.get("/repositories").text
    assert page.count("repository-summary-title") == 2


def test_forms_on_the_overview_return_to_it(world: World) -> None:
    world.refresh_page()
    page = world.client.get("/repositories").text
    assert f'hx-post="{world.url()}/refresh?overview=true"' in page
    entry = _entry("password_file", _password_file(world))
    refreshed = world.post(f"{world.url()}/refresh?overview=true", **entry)
    assert refreshed.headers["HX-Redirect"] == "/repositories"

    page = world.client.get("/repositories").text
    assert "set for this location" in page
    assert f'hx-post="{world.url()}/credentials/reset?overview=true"' in page
    reset = world.post(f"{world.url()}/credentials/reset?overview=true")
    assert reset.headers["HX-Redirect"] == "/repositories"
    assert "set for this location" not in world.client.get("/repositories").text


def test_last_read_is_shown_for_copies_only(world: World) -> None:
    world.refresh_page()

    assert "Last read:" in world.client.get(f"{world.url()}/snapshots").text
    local = world.client.get(f"{world.url('local:/backups/App')}/snapshots").text
    assert "Last read:" not in local
    assert "Not read yet" not in local


def test_reset_button_does_not_inherit_the_disabled_element_of_its_form(world: World) -> None:
    """HTMX aborts the request if the inherited selector matches nothing in the button."""
    world.refresh_page()
    world.post(f"{world.url()}/refresh", **_entry("password_file", _password_file(world)))

    page = world.client.get(f"{world.url()}/snapshots").text
    button = re.search(r'<button[^>]*/credentials/reset"[^>]*>', page)
    assert button is not None
    assert 'hx-disabled-elt="this"' in button[0]


def _password_file(world: World) -> str:
    path = world.root / "pw"
    path.write_text(SECRET, encoding="utf-8")
    return str(path)


def test_offsite_commands_never_lock_and_have_their_own_time_limits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.configure(
        CONFIG.replace('target = "Dav:/R/App"', "\\g").replace(
            "\\g", ('target = "Dav:/R/App"\nrclone_timeout = 77')
        )
    )
    world.refresh_page()
    base = f"{world.url()}/snapshots/aaaaaaaa"
    assert "found.txt" in world.post(f"{base}/browse?path=/").text
    assert world.post(f"{base}/prefetch?path=/").status_code == 200
    assert (
        world.post(
            "/restore/preview", location_id=world.url().rsplit("/", 1)[1], snapshot_id="aaaaaaaa"
        ).status_code
        == 200
    )

    offsite = [(argv, timeout) for argv, _env, timeout in world.restic.calls if argv[2] == OFFSITE]
    assert all("--no-lock" in argv for argv, _timeout in offsite)
    assert [timeout for _argv, timeout in offsite] == [120, 120, 120, 120, 77]
    assert all("--no-lock" not in argv for argv in world.restic.commands(LOCAL))

    world.restic.calls.clear()
    monkeypatch.setenv("DK_BROWSE_TIMEOUT", "9")
    world.post(f"{base}/browse?path=/other")
    assert world.restic.calls[-1][2] == 9


def test_remote_used_only_by_a_backup_keeps_locks_and_size(world: World) -> None:
    world.configure(
        '[jobs.Up.backup.Dav]\nrepository = "rclone:Dav:/R/App"\n'
        f'sources = ["/data"]\npassword = "{SECRET}"\n'
    )
    world.refresh_page()

    assert [argv[3] for argv in world.restic.commands(OFFSITE)] == ["cat", "stats", "snapshots"]


def test_backup_repository_that_is_also_a_target_is_read_once_without_lock(world: World) -> None:
    world.configure(
        CONFIG + '[jobs.Up.backup.Dav]\nrepository = "rclone:Dav:/R/App"\n'
        f'sources = ["/data"]\npassword = "{SECRET}"\n'
    )
    world.refresh_page()

    commands = world.restic.commands("rclone:Dav:/R/App")
    assert [argv[3:5] for argv in commands] == [
        ["--no-lock", "cat"],
        ["--no-lock", "stats"],
        ["--no-lock", "snapshots"],
    ]


def test_empty_list_is_stored_and_failed_read_changes_nothing(world: World) -> None:
    world.refresh_page()
    world.restic.repos[OFFSITE].error = "connection refused"
    response = world.post(f"{world.url()}/refresh")
    assert "connection refused" in response.text
    assert world.snapshots() == ["a"]

    world.restic.repos[OFFSITE] = Repo([])
    response = world.post(f"{world.url()}/refresh")
    assert response.headers["HX-Redirect"] == f"{world.url()}/snapshots"
    assert world.snapshots() == []


def test_lost_local_repository_does_not_hide_the_copy(world: World) -> None:
    del world.restic.repos[LOCAL]
    world.refresh_page()

    assert world.location("local:/backups/App") is None
    assert world.snapshots() == ["a"]
    page = world.client.get(f"{world.url()}/snapshots").text
    assert "Last read:" in page
    assert "repository-growth-data" not in page


def test_second_password_is_tried_and_remembered(world: World) -> None:
    world.configure(
        CONFIG + f'[jobs.Zz.backup.Old]\nrepository = "{LOCAL}"\n'
        'sources = ["/data"]\npassword = "old-secret"\n'
    )
    world.restic.repos[OFFSITE].passwords = {"old-secret"}
    world.refresh_page()
    assert world.snapshots() == ["a"]
    assert "From Zz: Old." in world.client.get(f"{world.url()}/snapshots").text

    world.restic.calls.clear()
    world.post(f"{world.url()}/refresh")
    assert {env["RESTIC_PASSWORD"] for _argv, env, _t in world.restic.calls} == {"old-secret"}


def test_other_errors_do_not_try_the_next_password(world: World) -> None:
    world.configure(
        CONFIG + f'[jobs.Zz.backup.Old]\nrepository = "{LOCAL}"\n'
        'sources = ["/data"]\npassword = "old-secret"\n'
    )
    world.restic.repos[OFFSITE].error = "timeout"
    world.refresh_page()

    assert len(world.restic.commands(OFFSITE)) == 1


def test_unread_location_asks_for_a_password_and_joins_its_repository(world: World) -> None:
    world.restic.repos[OFFSITE].passwords = {"old-secret"}
    world.refresh_page()
    page = world.client.get("/repositories").text
    assert "Password needed" in page
    # Was dort liegt, ist noch unbekannt. Eine Aufgabe allein ordnet den Ort nicht zu.
    assert page.count("repository-summary-title") == 2
    match = re.search(r'action="(/repositories/unread/\w+/refresh)"', page)
    assert match is not None

    empty = {"initial_mode": "password_env"}
    wrong = world.post(match[1], **_entry("password", "typed-wrong", **empty))
    assert "does not open this repository" in wrong.text
    right = world.post(match[1], **_entry("password", "old-secret", **empty))
    assert right.headers["HX-Redirect"] == "/repositories"

    page = world.client.get("/repositories").text
    assert "Not read yet" not in page
    # Das eingetippte Passwort wird nicht gemerkt, bekannt ist also weiterhin keines.
    assert "Password needed" in page
    assert page.count("repository-summary-title") == 1
    unknown = world.post(f"/repositories/unread/{'0' * 32}/refresh")
    assert "not part of the configuration" in unknown.text


@pytest.mark.parametrize("mode", ["password", "password_env", "password_file"])
def test_every_kind_of_entry_works_for_refresh_browse_and_restore(
    world: World, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    world.refresh_page()
    world.restic.repos[OFFSITE].passwords = {"typed-secret"}
    (world.root / "pw").write_text("typed-secret", encoding="utf-8")
    monkeypatch.setenv("TYPED", "typed-secret")
    value = {"password": "typed-secret", "password_env": "TYPED"}.get(mode, str(world.root / "pw"))
    entry = _entry(mode, value)
    base = f"{world.url()}/snapshots/aaaaaaaa"
    restore = {"location_id": world.url().rsplit("/", 1)[1], "snapshot_id": "aaaaaaaa"}

    assert "found.txt" in world.post(f"{base}/browse?path=/", **entry).text
    assert "restored" in world.post("/restore/preview", **restore, **entry).text
    assert "HX-Redirect" in world.post(f"{world.url()}/refresh", **entry).headers

    # Nur Verweise werden gemerkt, ein eingetipptes Passwort nie.
    unchanged = world.post(f"{world.url()}/refresh")
    assert ("HX-Redirect" in unchanged.headers) is (mode != "password")
    page = world.client.get(f"{base}/restore").text
    assert ("Set for this location." in page) is (mode != "password")
    world.post(f"{world.url()}/credentials/reset")
    assert "Set for this location." not in world.client.get(f"{base}/restore").text


def test_changed_field_never_falls_back(world: World) -> None:
    world.refresh_page()
    base = f"{world.url()}/snapshots/aaaaaaaa"
    assert "found.txt" in world.post(f"{base}/browse?path=/").text
    world.restic.calls.clear()

    wrong = _entry("password", "typed-wrong")
    restore = {"location_id": world.url().rsplit("/", 1)[1], "snapshot_id": "aaaaaaaa"}
    # Die Liste liegt im Cache. Sie darf trotzdem nicht erscheinen.
    browse = world.post(f"{base}/browse?path=/", **wrong).text
    assert "found.txt" not in browse and "does not open" in browse
    assert "does not open" in world.post("/restore/preview", **restore, **wrong).text
    assert "does not open" in world.post(f"{world.url()}/refresh", **wrong).text
    cleared = world.post(f"{world.url()}/refresh", **_entry("password_env", ""))
    assert "is empty" in cleared.text

    assert {env["RESTIC_PASSWORD"] for _argv, env, _t in world.restic.calls} == {"typed-wrong"}


def test_passwords_never_leave_memory(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    world.refresh_page()
    entry = _entry("password", "typed-wrong")
    base = f"{world.url()}/snapshots/aaaaaaaa"
    restore = {"location_id": world.url().rsplit("/", 1)[1], "snapshot_id": "aaaaaaaa"}
    bodies = [
        world.post(f"{base}/browse?path=/", **entry).text,
        world.post("/restore/preview", **restore, **entry).text,
        world.post(f"{world.url()}/refresh", **entry).text,
        *(
            world.client.get(url).text
            for url in ("/repositories", f"{world.url()}/snapshots", base, f"{base}/restore")
        ),
    ]
    page = world.client.get(f"{world.url()}/snapshots").text
    assert "From App: Main." in page and "Taken from the job" in page

    stored = b"".join(
        path.read_bytes()
        for path in world.root.rglob("*")
        if path.is_file() and path.name != "config.toml"
    )
    for secret in (SECRET, "typed-wrong"):
        assert all(secret not in body for body in bodies)
        assert secret.encode() not in stored
        assert secret not in caplog.text


def test_inactive_location_is_refreshed_alone_and_can_be_merged(world: World) -> None:
    world.refresh_page()
    active = world.location(OFFSITE_KEY)
    local = world.location("local:/backups/App")
    assert active is not None and local is not None
    refused = world.post(
        f"{world.url()}/merge",
        repository_id=active["repository_id"],
        target_location_id=local["location_id"],
    )
    assert "still used by a job" in refused.text

    world.configure(CONFIG.replace("Dav:/R/App", "Dav:/New"))
    world.restic.repos["rclone:Dav:/New"] = Repo(["c"])
    world.restic.calls.clear()
    world.refresh_page()
    assert not world.restic.commands(OFFSITE)
    world.post(f"{world.url()}/refresh")
    assert all("--no-lock" in argv for argv in world.restic.commands(OFFSITE))

    target = world.location("rclone:Dav:/New")
    assert target is not None
    merged = world.post(
        f"{world.url()}/merge",
        repository_id=target["repository_id"],
        target_location_id=target["location_id"],
    )
    assert merged.headers["HX-Redirect"] == "/repositories"
    assert world.location(OFFSITE_KEY) is None
    assert world.snapshots("rclone:Dav:/New") == ["c"]


def test_merge_reports_a_target_that_cannot_be_read_again(world: World) -> None:
    world.refresh_page()
    source = world.location(OFFSITE_KEY)
    target = world.location("local:/backups/App")
    assert source is not None and target is not None
    world.configure(CONFIG.replace("Dav:/R/App", "Dav:/New"))
    world.restic.repos[LOCAL].error = "gone"

    response = world.post(
        f"{world.url()}/merge",
        repository_id=source["repository_id"],
        target_location_id=target["location_id"],
    )

    assert "were merged, but the target could not be read again" in response.text


def test_delete_forgets_everything_stored_about_a_location(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TYPED", SECRET)
    world.refresh_page()
    world.post(f"{world.url()}/refresh", **_entry("password_env", "TYPED"))
    store = world.services.backup_artifact_store
    assert store.location_state(OFFSITE_KEY)["password_env"] == "TYPED"
    location = world.location(OFFSITE_KEY)
    assert location is not None

    world.post(f"{world.url()}/delete", repository_id=location["repository_id"])

    assert world.location(OFFSITE_KEY) is None
    assert store.location_state(OFFSITE_KEY) == {}


def test_state_of_a_location_that_left_the_configuration_is_pruned(world: World) -> None:
    world.restic.repos[OFFSITE].passwords = {"other"}
    world.refresh_page()
    store = world.services.backup_artifact_store
    assert store.location_state(OFFSITE_KEY) == {"rejected": True}

    world.configure(CONFIG.replace("Dav:/R/App", "Dav:/New"))
    world.refresh_page()

    assert store.location_state(OFFSITE_KEY) == {}


def test_missing_variable_is_named_and_asks_for_a_password(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NOT_SET", raising=False)
    world.configure(CONFIG.replace(f'password = "{SECRET}"', 'password_env = "NOT_SET"'))
    world.refresh_page()

    assert not world.restic.calls
    page = world.client.get("/repositories").text
    assert page.count("Password needed") == 2
    assert "Environment variable NOT_SET is not set" in page


def test_missing_password_file_does_not_block_the_password_of_the_job(world: World) -> None:
    world.refresh_page()
    path = Path(_password_file(world))
    world.post(f"{world.url()}/refresh", **_entry("password_file", str(path)))
    path.unlink()
    world.restic.calls.clear()

    base = f"{world.url()}/snapshots/aaaaaaaa"
    restore = {"location_id": world.url().rsplit("/", 1)[1], "snapshot_id": "aaaaaaaa"}
    assert "found.txt" in world.post(f"{base}/browse?path=/").text
    assert "restored" in world.post("/restore/preview", **restore).text
    assert "HX-Redirect" in world.post(f"{world.url()}/refresh").headers
    assert {env["RESTIC_PASSWORD"] for _argv, env, _t in world.restic.calls} == {SECRET}
    assert "From App: Main." in world.client.get(f"{world.url()}/snapshots").text


def test_missing_password_file_is_named_if_nothing_else_is_known(world: World) -> None:
    world.refresh_page()
    path = Path(_password_file(world))
    world.post(f"{world.url()}/refresh", **_entry("password_file", str(path)))
    path.unlink()
    world.configure('[jobs.App.rclone.Main]\nsource = "/backups/App"\ntarget = "Dav:/R/App"\n')

    message = f"Password file {path} does not exist"
    assert message in world.post(f"{world.url()}/refresh").text
    page = world.client.get("/repositories").text
    assert "Password needed" in page and message in page


def _deny_access(monkeypatch: pytest.MonkeyPatch, denied: str, *, directory: bool) -> None:
    """Act as a user without rights on a file, or on the directory holding it.

    Patched instead of ``chmod``, which has no effect on tests running as root.
    """
    real_stat, real_access = os.stat, os.access

    def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if directory and str(path) == denied:
            raise PermissionError(errno.EACCES, "Permission denied", denied)
        return real_stat(path, *args, **kwargs)

    def access(path: Any, *args: Any, **kwargs: Any) -> bool:
        return str(path) != denied and real_access(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(os, "access", access)


@pytest.mark.parametrize("directory", [True, False])
def test_unreadable_password_file_is_reported(
    world: World, monkeypatch: pytest.MonkeyPatch, directory: bool
) -> None:
    world.refresh_page()
    path = _password_file(world)
    _deny_access(monkeypatch, path, directory=directory)

    response = world.post(f"{world.url()}/refresh", **_entry("password_file", path))

    assert "is not readable" in response.text
    assert "HX-Redirect" not in response.headers


@pytest.mark.parametrize("directory", [True, False])
def test_remembered_password_file_that_became_unreadable_is_skipped(
    world: World, monkeypatch: pytest.MonkeyPatch, directory: bool
) -> None:
    world.refresh_page()
    path = _password_file(world)
    world.post(f"{world.url()}/refresh", **_entry("password_file", path))
    _deny_access(monkeypatch, path, directory=directory)

    assert "from App: Main" in world.client.get("/repositories").text
    assert "HX-Redirect" in world.post(f"{world.url()}/refresh").headers


def test_known_copy_stays_readable_after_its_backup_left_the_configuration(world: World) -> None:
    world.refresh_page()
    world.configure('[jobs.App.rclone.Main]\nsource = "/backups/App"\ntarget = "Dav:/R/App"\n')

    page = world.client.get(f"{world.url()}/snapshots").text
    assert "Rclone target &middot; App: Main" in page
    assert "no password for this location" in page
    refreshed = world.post(f"{world.url()}/refresh", **_entry("password", SECRET, "password_env"))
    assert "HX-Redirect" in refreshed.headers


def _run(world: World, *, steps: list[str] | None, results: dict[str, bool], dry_run: bool) -> bool:
    config = world.services.config_service.load_active_config()
    runner = JobRunner(
        "App",
        config.jobs["App"],
        dry_run=dry_run,
        on_rclone_success=world.services.backup_stats_collector.collect_rclone_target_async,
    )

    async def rclone(task: Any) -> bool:
        return results[task.target]

    with (
        patch("src.core.workflow.RcloneExecutor") as rclone_mock,
        patch("src.core.workflow.BackupExecutor") as backup_mock,
    ):
        rclone_mock.return_value.execute = rclone
        backup_mock.return_value.execute = AsyncMock(return_value=False)
        if steps is None:
            return asyncio.run(runner.run_step("rclone.Main"))
        return asyncio.run(runner.run_workflow("All"))


@pytest.mark.parametrize("dry_run", [False, True])
def test_upload_reads_the_target_afterwards_but_not_in_a_dry_run(
    world: World, dry_run: bool
) -> None:
    assert _run(world, steps=None, results={"Dav:/R/App": True}, dry_run=dry_run) is True
    assert (world.location(OFFSITE_KEY) is None) is dry_run
    assert not world.restic.commands(LOCAL)


def test_failed_read_keeps_the_upload_successful_and_is_in_the_job_log(world: World) -> None:
    world.restic.repos[OFFSITE].error = "connection refused"

    assert _run(world, steps=None, results={"Dav:/R/App": True}, dry_run=False) is True

    log = "".join(path.read_text() for path in (world.root / "log" / "App").rglob("*.log"))
    assert "could not be updated: Could not read rclone:Dav:/R/App" in log
    assert "connection refused" in log


def test_workflow_reads_successful_uploads_even_if_another_step_fails(world: World) -> None:
    second = '[jobs.App.rclone.Second]\nsource = "/backups/App"\ntarget = "Dav:/Second"\n'
    # Zweite Aufgabe mit demselben Ziel: Es wird trotzdem nur einmal gelesen.
    second += '[jobs.App.rclone.Third]\nsource = "/backups/App"\ntarget = "Dav:/R/App"\n'
    steps = ["backup.Main", "rclone.Main", "rclone.Second", "rclone.Third"]
    world.configure(
        CONFIG + second + f"[jobs.App.workflow.All]\ncontinue_on_error = true\n"
        f"steps = {json.dumps(steps)}\n"
    )

    results = {"Dav:/R/App": True, "Dav:/Second": False}
    assert _run(world, steps=steps, results=results, dry_run=False) is False

    assert world.snapshots() == ["a"]
    assert len(world.restic.commands(OFFSITE)) == 2
    assert not world.restic.commands("rclone:Dav:/Second")


def test_target_with_ordinary_files_is_not_read(world: World) -> None:
    collector = world.services.backup_stats_collector

    asyncio.run(collector.collect_rclone_target_async("Media", "Up"))

    assert not world.restic.calls


def test_copy_is_never_a_startable_task(world: World) -> None:
    world.refresh_page()

    config = world.services.config_service.load_active_config()
    assert list(config.jobs["App"].backup) == ["Main"]
    with pytest.raises(ServiceError):
        asyncio.run(world.services.run_service.start_run("App", "backup.Offsite"))


def test_upload_observes_absolute_path_even_with_relative_backup(world: World) -> None:
    # On a local or SFTP remote, /R/App and R/App can be different repositories.
    relative = "rclone:Dav:R/App"
    world.restic.repos[relative] = Repo([], repository_id="other-repository")
    world.configure(
        CONFIG + f'\n[jobs.App.backup.Other]\nrepository = "{relative}"\n'
        f'sources = ["/data"]\npassword = "{SECRET}"\n'
    )
    asyncio.run(world.services.backup_stats_collector.collect_rclone_target_async("App", "Main"))
    assert [argv[2] for argv, _, _ in world.restic.calls] == [OFFSITE, OFFSITE]


def test_workflow_observes_both_remote_paths(world: World) -> None:
    relative = "rclone:Dav:R/App"
    world.restic.repos[relative] = Repo(["b"], repository_id="other")
    steps = ["rclone.Main", "rclone.Relative"]
    world.configure(
        CONFIG + '[jobs.App.rclone.Relative]\nsource = "/backups/App"\ntarget = "Dav:R/App"\n'
        f"[jobs.App.workflow.All]\nsteps = {json.dumps(steps)}\n"
    )
    assert _run(world, steps=steps, results={"Dav:/R/App": True, "Dav:R/App": True}, dry_run=False)
    for refresh in (False, True):
        if refresh:
            world.refresh_page()
        assert world.snapshots() == ["a"]
        assert world.snapshots(relative) == ["b"]
        assert world.url() != world.url(relative)


def _location_id(world: World) -> str:
    return world.url().rsplit("/", 1)[1]


@pytest.mark.parametrize("operation", ["preview", "dry_run", "restore"])
@pytest.mark.parametrize("mode", ["password_env", "password_file", "password"])
def test_restore_remembers_only_reusable_credentials_for_next_refresh(
    world: World, monkeypatch: pytest.MonkeyPatch, operation: str, mode: str
) -> None:
    world.refresh_page()
    password = "previous-value"
    world.restic.repos[OFFSITE].passwords = {password}
    monkeypatch.setenv("COPY_PASSWORD", password)
    file = world.root / "pw"
    file.write_text(password)
    value = {"password_env": "COPY_PASSWORD", "password_file": str(file)}.get(mode, password)
    services = world.services
    entry = CredentialInput(mode, value, "password", "")
    access = services.repository_browser_service.location_access(_location_id(world), entry)

    async def restore() -> None:
        args = (access.job, access.name, "aaaaaaaa")
        if operation == "preview":
            result = await services.restore_service.preview_restore(
                *args, mode="pattern", access=access
            )
            assert result.ok
        else:
            record = await services.restore_service.start_restore(
                *args, mode="pattern", access=access, dry_run=operation == "dry_run"
            )
            run = await services.run_manager.join(record.restore_id)
            assert run.status.value == "success"

    asyncio.run(restore())
    store = services.backup_artifact_store
    state = store.location_state(OFFSITE_KEY)
    assert password not in str(state)
    if mode != "password":
        assert state[mode] == value
    assert ("HX-Redirect" in world.post(f"{world.url()}/refresh").headers) == (mode != "password")
    world.post(f"{world.url()}/credentials/reset")
    assert mode not in store.location_state(OFFSITE_KEY)


def test_failed_cancelled_and_direct_restore_preserve_existing_state(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.refresh_page()
    store = world.services.backup_artifact_store
    store.update_location_state(OFFSITE_KEY, password_env="OLD", matched="location")
    before = store.location_state(OFFSITE_KEY)
    monkeypatch.setenv("NEW", "wrong")
    entry = CredentialInput("password_env", "NEW", "password", "")
    access = world.services.repository_browser_service.location_access(_location_id(world), entry)
    preview = world.services.restore_service.preview_restore

    async def run() -> None:
        args = (access.job, access.name, "aaaaaaaa")
        assert not (await preview(*args, mode="pattern", access=access)).ok
        world.restic.repos[OFFSITE].error = "connection failed"
        assert not (await preview(*args, mode="pattern", access=access)).ok
        with patch("src.services.restore.stream_command", side_effect=asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await preview(*args, mode="pattern", access=access)
        local = store.location_state("local:/backups/App")
        assert (await preview("App", "Main", "aaaaaaaa", mode="pattern")).ok
        assert store.location_state("local:/backups/App") == local

    asyncio.run(run())
    assert store.location_state(OFFSITE_KEY) == before


def test_restore_success_survives_reference_write_error(world: World) -> None:
    world.refresh_page()
    entry = CredentialInput("password_file", _password_file(world), "password", "")
    access = world.services.repository_browser_service.location_access(_location_id(world), entry)
    with patch(
        "src.services.restore.LocationAccessService.remember_accepted",
        side_effect=RuntimeError("sensitive info"),
    ):
        result = asyncio.run(
            world.services.restore_service.preview_restore(
                access.job, access.name, "aaaaaaaa", mode="pattern", access=access
            )
        )
    assert result.ok
    log = "".join(path.read_text() for path in (world.root / "log" / "App").rglob("*.log"))
    assert "Could not save the password reference" in log
    assert "sensitive info" not in log


@pytest.mark.parametrize("rotation", ["overwrite", "replace", "delete", "unreadable"])
@pytest.mark.parametrize("recursive", [False, True])
def test_browse_rechecks_password_file_after_rotation(
    world: World, rotation: str, recursive: bool
) -> None:
    world.refresh_page()
    password_file = world.root / "restic.pw"
    password_file.write_text(SECRET)
    entry = _entry("password_file", str(password_file))
    url = f"{world.url()}/snapshots/aaaaaaaa"
    browse = f"{url}/browse?path=/"
    assert (
        "found.txt" in world.post(f"{url}/prefetch?path=/" if recursive else browse, **entry).text
    )
    world.restic.calls.clear()
    assert "found.txt" in world.post(browse, **entry).text
    assert not world.restic.calls
    wrong = "x" * len(SECRET)
    if rotation == "overwrite":
        password_file.write_text(wrong)
    elif rotation == "replace":
        replacement = world.root / "replacement"
        replacement.write_text(wrong)
        replacement.replace(password_file)
    elif rotation == "delete":
        password_file.unlink()
    else:
        with patch("src.services.location_access.os.access", return_value=False):
            assert "found.txt" not in world.post(browse, **entry).text
        assert not world.services.repository_browser_service._browse_cache
        return
    response = world.post(browse, **entry)
    assert "found.txt" not in response.text
    if rotation != "delete":
        assert "does not open" in response.text


@pytest.mark.parametrize("recursive", [False, True])
def test_rotation_during_ls_never_populates_the_new_scope(world: World, recursive: bool) -> None:
    world.refresh_page()
    path = Path(_password_file(world))
    entry = _entry("password_file", str(path))
    url = f"{world.url()}/snapshots/aaaaaaaa"

    async def rotate(*args: Any, **kwargs: Any) -> StreamedCommandResult:
        result = await world.restic.stream(*args, **kwargs)
        path.write_text("invalid")
        return result

    with patch("src.services.repository_browser.stream_command", rotate):
        view = world.post(f"{url}/{'prefetch' if recursive else 'browse'}?path=/", **entry)
    assert "found.txt" not in view.text
    assert "does not open" in world.post(f"{url}/browse?path=/", **entry).text
    assert "password_file" not in world.services.backup_artifact_store.location_state(OFFSITE_KEY)


def test_cached_list_never_confirms_credentials_and_job_password_changes_apply(
    world: World,
) -> None:
    world.refresh_page()
    url = f"{world.url()}/snapshots/aaaaaaaa/browse?path=/"
    assert "found.txt" in world.post(url).text
    store = world.services.backup_artifact_store
    store.update_location_state(OFFSITE_KEY, rejected=True, matched=None)
    world.restic.calls.clear()
    assert "found.txt" in world.post(url).text
    assert not world.restic.calls
    assert store.location_state(OFFSITE_KEY)["rejected"]
    world.configure(CONFIG.replace(SECRET, "changed"))
    assert "found.txt" not in world.post(url).text
    assert len(world.restic.calls) == 1


def test_recursive_index_uses_winning_candidate_and_checks_saved_file(world: World) -> None:
    world.refresh_page()
    password_file = Path(_password_file(world))
    store = world.services.backup_artifact_store
    store.update_location_state(OFFSITE_KEY, password_file=str(password_file), matched="App.Main")
    world.configure(CONFIG.replace(SECRET, "invalid"))
    world.restic.calls.clear()
    url = f"{world.url()}/snapshots/aaaaaaaa"
    assert "found.txt" in world.post(f"{url}/prefetch?path=/").text
    assert len(world.restic.calls) == 2
    assert store.location_state(OFFSITE_KEY)["matched"] == "location"
    assert "found.txt" in world.post(f"{url}/browse?path=/").text
    assert len(world.restic.calls) == 2
    password_file.write_text("invalid")
    assert "found.txt" not in world.post(f"{url}/browse?path=/").text


async def _run_task(world: World, selector: str, scheduled: bool) -> None:
    services = world.services
    if not scheduled:
        record = await services.run_service.start_run(f"App.{selector}")
        run = await services.run_manager.join(record.run_id)
        assert run.status.value == "success"
        return
    config = services.config_service.load_active_config()
    collector = services.backup_stats_collector
    scheduler = CronScheduler(
        config,
        owner="gui",
        lock_dir=world.root / "lock",
        log_base_dir=world.root / "log",
        history_db_path=services.backup_artifact_store.db_path,
        on_backup_success=collector.collect_and_store_async,
        on_rclone_success=collector.collect_rclone_target_async,
    )
    scheduler._run_manager = services.run_manager
    kind, name = selector.split(".")
    await getattr(scheduler, f"_run_{kind}")(config, "App", name)
    (record,) = await services.run_manager.list()
    run = await services.run_manager.join(record.run_id)
    assert run.status.value == "success"


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("selector", ["rclone.Main", "workflow.All"])
def test_config_edit_during_upload_does_not_redirect_read(
    world: World, scheduled: bool, selector: str
) -> None:
    new_target = "rclone:Dav:/R/Other"
    world.restic.repos[new_target] = Repo(["b"], repository_id="other-repository")
    # The only password comes from a different job.
    world.configure(
        CONFIG.replace("App.backup", "Source.backup")
        + '\n[jobs.App.workflow.All]\nsteps=["rclone.Main"]\n'
    )

    async def upload(task: Any) -> bool:
        assert task.target == "Dav:/R/App"
        edited = CONFIG.replace("Dav:/R/App", "Dav:/R/Other")
        if selector == "workflow.All":
            edited = edited.replace("App.rclone.Main", "App.rclone.Renamed")
        world.configure(edited)
        return True

    with patch("src.core.workflow.RcloneExecutor") as executor:
        executor.return_value.execute = upload
        asyncio.run(_run_task(world, selector, scheduled))
    assert [argv[2] for argv, _, _ in world.restic.calls] == [OFFSITE, OFFSITE]
    assert world.snapshots() == ["a"]
    world.restic.calls.clear()
    world.refresh_page()
    assert world.snapshots(new_target) == ["b"]
    assert not world.restic.commands(OFFSITE)


@pytest.mark.parametrize("scheduled", [False, True])
def test_config_edit_during_backup_preserves_stats_and_identity_reread(
    world: World, scheduled: bool
) -> None:
    world.refresh_page()
    world.restic.calls.clear()
    world.restic.repos[LOCAL].repository_id = "replaced"
    world.restic.repos["/new"] = Repo(["c"], repository_id="new")

    async def backup(task: Any) -> bool:
        assert task.repository == LOCAL
        world.configure(CONFIG.replace(LOCAL, "/new"))
        return True

    with patch("src.core.workflow.BackupExecutor") as executor:
        executor.return_value.execute = backup
        executor.return_value.summary = None
        asyncio.run(_run_task(world, "backup.Main", scheduled))
    assert [argv[2] for argv, _, _ in world.restic.calls] == [LOCAL] * 4
    commands = world.restic.commands(LOCAL)
    assert [cmd[3] for cmd in commands] == ["cat", "stats", "snapshots", "snapshots"]
    assert "--latest" in commands[2] and "--latest" not in commands[3]
    world.refresh_page()
    assert world.snapshots("local:/new") == ["c"]


def test_overlapping_uploads_keep_independent_configurations(world: World) -> None:
    other = "rclone:Dav:/R/Other"
    world.restic.repos[other] = Repo(["b"], repository_id="other", passwords={"different"})

    async def scenario() -> None:
        started, finish = asyncio.Event(), asyncio.Event()

        async def upload(task: Any) -> bool:
            if task.target == "Dav:/R/App":
                started.set()
                await finish.wait()
            return True

        with patch("src.core.workflow.RcloneExecutor") as executor:
            executor.return_value.execute = upload
            first = asyncio.create_task(_run_task(world, "rclone.Main", False))
            await asyncio.wait_for(started.wait(), 5)
            world.configure(
                CONFIG.replace("Dav:/R/App", "Dav:/R/Other")
                .replace(LOCAL, "/other")
                .replace("App.rclone.Main", "App.rclone.Next")
                .replace(SECRET, "different")
            )
            try:
                await _run_task(world, "rclone.Next", False)
            finally:
                finish.set()
                await first

    asyncio.run(scenario())
    assert world.snapshots(other) == ["b"]
    assert world.snapshots() == ["a"]


def test_upgrade_reads_both_configured_paths_without_sharing_password_reference(
    world: World,
) -> None:
    relative = "rclone:Dav:R/App"
    world.refresh_page()
    old_url = world.url()
    store = world.services.backup_artifact_store
    entry = _entry("password_file", _password_file(world))
    assert "HX-Redirect" in world.post(f"{old_url}/refresh", **entry).headers
    with closing(store.connect()) as conn:
        conn.execute(
            "UPDATE repository_locations SET repository_location_key=? "
            "WHERE repository_location_key=?",
            (relative, OFFSITE),
        )
        conn.execute(
            "UPDATE appdata_meta SET key=? WHERE key=?",
            (LOCATION_STATE_META_PREFIX + relative, LOCATION_STATE_META_PREFIX + OFFSITE),
        )
        conn.execute("DELETE FROM appdata_meta WHERE key=?", (MIGRATION_KEY,))
    world.configure(
        CONFIG + '[jobs.App.backup.Other]\nrepository="rclone:Dav:R/App"\n'
        'sources=["/data"]\npassword="different"\n'
    )
    world.restic.repos[relative] = Repo(["c"], {"different"}, "other")
    assert world.services.backup_stats_collector.is_known_repository(relative)
    assert world.location(relative) is None
    world.restic.calls.clear()
    world.refresh_page()
    assert world.url() == old_url
    assert world.snapshots() == ["a"]
    assert world.snapshots(relative) == ["c"]
    assert "password_file" in store.location_state(OFFSITE)
    assert "password_file" not in store.location_state(relative)
    assert all(
        env["RESTIC_PASSWORD"] == "different"
        for argv, env, _ in world.restic.calls
        if argv[2] == relative
    )


def test_retention_protects_locations_from_both_configurations(world: World) -> None:
    store = world.services.backup_artifact_store
    before = world.services.config_service.load_active_config()
    for path in ["App", "New", *(f"inactive{i}" for i in range(11))]:
        key = f"rclone:Dav:/R/{path}"
        store.resolve_observed_location(
            backend="restic",
            backend_repository_id="repo-id",
            repository_location_key=key,
            display_repository=key,
        )
    world.configure(CONFIG.replace("Dav:/R/App", "Dav:/R/New"))
    with patch.object(store, "_retention_count", 10):
        asyncio.run(
            world.services.backup_stats_collector.collect_rclone_target_async(
                "App", "Main", config=before
            )
        )
    assert world.location(OFFSITE) is not None
    assert world.location("rclone:Dav:/R/New") is not None
    assert world.location("rclone:Dav:/R/inactive0") is None
