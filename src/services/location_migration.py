"""One-time split of v1.2.0 Rclone location keys, independent of schema generation."""

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from ..core.locking import canonical_resource_id
from ..core.repository_locations import is_rclone_repository, location_key

MIGRATION_KEY = "rclone_location_keys_v2"
LOCATION_STATE_META_PREFIX = "repository_location_state:"
PENDING_PREFIX = "repository_location_pending:"
ORPHAN_PREFIX = "repository_location_unassigned:"
BACKUP_SUFFIX = ".pre-location.bak"


def migration_done(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute("SELECT 1 FROM appdata_meta WHERE key = ?", (MIGRATION_KEY,)).fetchone()
        is not None
    )


def _backup(conn: sqlite3.Connection) -> Path | None:
    """Hold the writer reservation, but use a separate reader for SQLite's backup API."""
    filename = conn.execute("PRAGMA database_list").fetchone()[2]
    if not filename:  # In-memory database
        return None
    path = Path(filename)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f"{path.name}.pre-location-", suffix=".tmp", delete=False
    ) as file:
        temporary = Path(file.name)
    try:
        with (
            closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as reader,
            closing(sqlite3.connect(temporary)) as backup,
        ):
            reader.backup(backup)
        # One fixed name: a retry replaces the copy of a failed attempt, which was rolled back.
        return temporary.replace(path.with_name(path.name + BACKUP_SUFFIX))
    finally:
        temporary.unlink(missing_ok=True)


def _variants(key: str) -> set[str]:
    """The old normalizer stripped leading slashes and mapped both roots to '/'."""
    prefix, path = key.removeprefix("rclone:").split(":", 1)
    relative = path.lstrip("/")
    return {f"rclone:{prefix}:{relative}", f"rclone:{prefix}:/{relative}"}


def migrate_locations(conn: sqlite3.Connection) -> Path | None:
    """Called under BEGIN IMMEDIATE. No backend probes or new identities here.

    Returns:
        The safety copy, which the caller deletes after the commit. None if
        there was nothing to migrate.
    """
    if migration_done(conn):  # Another process may have upgraded while we waited.
        return None
    moves: dict[str, str] = {}
    for old, display in conn.execute(
        "SELECT repository_location_key, display_repository FROM repository_locations"
    ):
        if not is_rclone_repository(old):
            continue  # Local symlinks may resolve differently today.
        new = location_key(display)
        if old not in {new, canonical_resource_id(display, allow_direct_rclone=True)}:
            raise sqlite3.IntegrityError("Rclone location key does not match stored path")
        moves[old] = new
    states = {
        key.removeprefix(LOCATION_STATE_META_PREFIX)
        for (key,) in conn.execute(
            "SELECT key FROM appdata_meta WHERE key GLOB ?",
            (LOCATION_STATE_META_PREFIX + "rclone:*",),
        )
    }
    sources = moves.keys() | states
    destinations = set(moves.values())
    if len(destinations) != len(moves) or any(
        not is_rclone_repository(new) or (new != old and new in sources)
        for old, new in moves.items()
    ):
        raise sqlite3.IntegrityError("Conflicting Rclone location keys or password references")

    # Unrecorded spellings may have been used too. Block auto_init until observed,
    # without copying credentials, snapshot associations or repository IDs.
    pending = set[str]()
    for old in sources:
        # The old key of a remote with "/" in its options repeats the prefix.
        pending.update(_variants(moves.get(old) or location_key(old.removeprefix("rclone:"))))
    backup = _backup(conn) if sources else None
    for old, new in moves.items():
        if old != new:
            conn.execute(
                "UPDATE repository_locations SET repository_location_key = ? "
                "WHERE repository_location_key = ?",
                (new, old),
            )
            conn.execute(
                "UPDATE appdata_meta SET key = ? WHERE key = ?",
                (LOCATION_STATE_META_PREFIX + new, LOCATION_STATE_META_PREFIX + old),
            )
    for old in states - moves.keys():
        # No display path to decide which spelling owned this reference.
        conn.execute(
            "UPDATE appdata_meta SET key = ? WHERE key = ?",
            (ORPHAN_PREFIX + old, LOCATION_STATE_META_PREFIX + old),
        )
    conn.executemany(
        "INSERT INTO appdata_meta (key, value) VALUES (?, '1')",
        [(PENDING_PREFIX + key,) for key in pending - destinations],
    )
    conn.execute("INSERT INTO appdata_meta (key, value) VALUES (?, '1')", (MIGRATION_KEY,))
    return backup
