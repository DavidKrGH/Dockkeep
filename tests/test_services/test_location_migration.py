"""Upgrade an AppData database with v1.2.0 location keys."""

import sqlite3
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from src.core.locking import canonical_resource_id
from src.core.repository_locations import location_key
from src.services.appdata_schema import TARGET_TABLES, connect_appdata_db
from src.services.location_migration import LOCATION_STATE_META_PREFIX, MIGRATION_KEY, ORPHAN_PREFIX
from src.services.repository_artifact_store import RepositoryArtifactStore

ABSOLUTE = "rclone:Dav:/R/App"
RELATIVE = "rclone:Dav:R/App"
ORPHAN = "rclone:Dav:missing"


@pytest.fixture
def legacy(tmp_path: Path) -> Path:
    db = tmp_path / "appdata.db"
    store = RepositoryArtifactStore(db)
    with closing(store.connect()) as conn:
        conn.execute("""INSERT INTO runs VALUES (
            'run','gui','job_task','Job','backup','Main','2026-01-01',NULL,'success',NULL,0)""")
        conn.execute("""INSERT INTO run_steps VALUES (
            'step','run',1,'backup.Main','restic','backup','Main','2026-01-01',NULL,
            'success',NULL,'{}')""")
    for i, display in enumerate((ABSOLUTE, "rclone:Dav:other", "/local", "rclone:Inactive:/old")):
        key = canonical_resource_id(display)
        assert store.persist_backup_run(
            job="Job",
            backup="Main",
            repository_location_key=key,
            display_repository=display,
            backend_repository_id=str(i),
            run_step_id="step",
            artifacts=[dict(id=str(i) * 64, time="2026-01-01T10:00:00Z")],
            stats={"total_size": 32},
        )
        store.update_location_state(key, password_env=f"VAR_{i}", matched="location")
    store.update_location_state(ORPHAN, password_file="/missing")
    with closing(store.connect()) as conn:
        conn.execute("DELETE FROM appdata_meta WHERE key = ?", (MIGRATION_KEY,))
    return db


def _rows(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    return {
        table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]
        for table in (*TARGET_TABLES, "appdata_meta")
    }


def _copies(db: Path) -> list[Path]:
    return [path for path in db.parent.iterdir() if "pre-location" in path.name]


def test_migration_preserves_history_ids_references_and_wal(legacy: Path) -> None:
    with closing(sqlite3.connect(legacy)) as conn:
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("INSERT INTO appdata_meta VALUES ('wal_probe', 'latest')")
        conn.commit()
        before = _rows(conn)
        with closing(connect_appdata_db(legacy)) as upgraded:
            after = _rows(upgraded)
        with closing(connect_appdata_db(legacy)) as restarted:
            assert _rows(restarted) == after
        assert not _copies(legacy)

    for table in TARGET_TABLES:
        if table != "repository_locations":
            assert after[table] == before[table]
    meta = dict(after["appdata_meta"])
    assert meta[MIGRATION_KEY] == "1"
    for old, new in zip(before["repository_locations"], after["repository_locations"], strict=True):
        location, repository, key, display = old
        destination = display if display.startswith("rclone:") else key
        assert new == (location, repository, destination, display)
        assert (
            meta[LOCATION_STATE_META_PREFIX + destination]
            == dict(before["appdata_meta"])[LOCATION_STATE_META_PREFIX + key]
        )
    assert (
        meta[ORPHAN_PREFIX + ORPHAN]
        == dict(before["appdata_meta"])[LOCATION_STATE_META_PREFIX + ORPHAN]
    )


def test_ambiguous_keys_guard_both_paths_without_copying_identity_or_state(legacy: Path) -> None:
    store = RepositoryArtifactStore(legacy)
    for key in (RELATIVE, "rclone:Dav:/other", ORPHAN, "rclone:Dav:/missing"):
        assert store.requires_existing_repository(key)
        assert store.resolve_location(key) is None
        assert not store.location_state(key)
    assert not store.requires_existing_repository("rclone:Dav:/new")
    original = store.resolve_location(ABSOLUTE)
    row = store.resolve_observed_location(
        backend="restic",
        backend_repository_id="different",
        repository_location_key=RELATIVE,
        display_repository=RELATIVE,
    )
    assert original and row["repository_id"] != original["repository_id"]
    assert store.delete_location(str(row["repository_id"]), str(row["location_id"]))
    assert not store.requires_existing_repository(RELATIVE)
    assert store.resolve_location(ABSOLUTE) == original
    assert store.location_state(ABSOLUTE)["password_env"] == "VAR_0"


@pytest.mark.parametrize("failure", ["marker", "reference", "location"])
def test_failed_upgrade_leaves_all_data_unchanged(legacy: Path, failure: str) -> None:
    with closing(sqlite3.connect(legacy)) as conn:
        if failure == "marker":
            conn.execute(f"""CREATE TRIGGER stop_upgrade BEFORE INSERT ON appdata_meta
                        WHEN NEW.key = '{MIGRATION_KEY}'
                        BEGIN SELECT RAISE(ABORT, 'marker failed'); END""")
        elif failure == "reference":
            conn.execute(
                "INSERT INTO appdata_meta VALUES (?, 'existing')",
                (LOCATION_STATE_META_PREFIX + ABSOLUTE,),
            )
        else:
            conn.execute(
                "INSERT INTO repository_locations SELECT 'other', repository_id, ?, ? "
                "FROM repository_locations WHERE repository_location_key = ?",
                (ABSOLUTE, ABSOLUTE, RELATIVE),
            )
        conn.commit()
        before = _rows(conn)
        with pytest.raises(sqlite3.IntegrityError):
            connect_appdata_db(legacy)
        assert _rows(conn) == before
        if failure == "marker":
            # A second failed start replaces the copy, which includes WAL data.
            with pytest.raises(sqlite3.IntegrityError):
                connect_appdata_db(legacy)
            (backup,) = _copies(legacy)
            assert backup.stat().st_mode & 0o077 == 0
            with closing(sqlite3.connect(backup)) as saved:
                assert _rows(saved) == before
            conn.execute("DROP TRIGGER stop_upgrade")
            with closing(connect_appdata_db(legacy)) as retry:
                assert MIGRATION_KEY in dict(_rows(retry)["appdata_meta"])
            assert not _copies(legacy)


def test_upgrade_does_not_need_hardlinks(legacy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unsupported(*_: object, **__: object) -> None:
        raise PermissionError("no hardlinks")

    monkeypatch.setattr("os.link", unsupported)
    monkeypatch.setattr(Path, "hardlink_to", unsupported)
    assert ABSOLUTE in {row[2] for row in _open_locations(legacy)}


def test_upgrade_succeeds_if_the_copy_cannot_be_deleted(
    legacy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unlink = Path.unlink

    def refuse(path: Path, missing_ok: bool = False) -> None:
        if path.suffix == ".bak":
            raise PermissionError("denied")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)
    assert ABSOLUTE in {row[2] for row in _open_locations(legacy)}


@pytest.mark.parametrize("display", ["/local", "rclone:nas,key_file=/config/id:/backup"])
def test_upgrade_without_copy_or_with_slash_in_remote_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, display: str
) -> None:
    db = tmp_path / "appdata.db"
    store = RepositoryArtifactStore(db)
    # v1.2.0 stored the key with allow_direct_rclone.
    old = canonical_resource_id(display, allow_direct_rclone=True)
    repository_id = store.find_or_create_repository("restic", "id")
    store.upsert_location(repository_id, old, display)
    store.update_location_state(old, password_env="VAR")
    with closing(store.connect()) as conn:
        conn.execute("DELETE FROM appdata_meta WHERE key = ?", (MIGRATION_KEY,))
    copies: list[object] = []
    monkeypatch.setattr("src.services.location_migration._backup", lambda conn: copies.append(conn))
    key = location_key(display)
    assert store.resolve_location(key)
    assert store.location_state(key)["password_env"] == "VAR"
    assert len(copies) == (display != "/local")


def _open_locations(db: Path) -> list[tuple]:
    with closing(connect_appdata_db(db)) as conn:
        return _rows(conn)["repository_locations"]


def test_parallel_processes_migrate_only_once(legacy: Path) -> None:
    with ProcessPoolExecutor(max_workers=3) as pool:
        rows = list(pool.map(_open_locations, [legacy] * 6))
    assert all(locations == rows[0] for locations in rows)
    assert ABSOLUTE in {row[2] for row in rows[0]}
    assert not _copies(legacy)
