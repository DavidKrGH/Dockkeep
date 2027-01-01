"""Mapping of repository locations across backups and Rclone tasks."""

from src.core.locking import resource_for_rclone_endpoint, resource_for_repository
from src.core.repository_locations import (
    LocationRole,
    LocationUser,
    configured_locations,
    endpoint_is_repository,
    location_key,
)
from tests.config_builders import raw_backup_task, raw_rclone_task, resolved_app_config


def _locations(jobs: dict[str, dict[str, object]]):
    return configured_locations(resolved_app_config({"jobs": jobs}))


def test_same_location_of_several_jobs_appears_once_with_every_role() -> None:
    locations = _locations(
        {
            "App": {
                "backup": {"Main": raw_backup_task(repository="/backups/App")},
                "rclone": {"Main": raw_rclone_task(source="/backups/App/", target="Dav:/R/App")},
            },
            "Direct": {"backup": {"Up": raw_backup_task(repository="rclone:Dav:/R/App")}},
        }
    )

    assert set(locations) == {"local:/backups/App", "rclone:Dav:/R/App"}
    # Backup und Rclone-Aufgabe heissen gleich und bleiben trotzdem unterscheidbar.
    assert locations["local:/backups/App"].users == (
        LocationUser(LocationRole.BACKUP, "App", "Main"),
        LocationUser(LocationRole.RCLONE_SOURCE, "App", "Main"),
    )
    assert locations["rclone:Dav:/R/App"].users == (
        LocationUser(LocationRole.BACKUP, "Direct", "Up"),
        LocationUser(LocationRole.RCLONE_TARGET, "App", "Main"),
    )


def test_ordinary_files_have_no_password_backups() -> None:
    locations = _locations({"Media": {"rclone": {"Up": raw_rclone_task(source="/media")}}})

    assert all(location.backups == () for location in locations.values())


def test_password_backups_prefer_own_then_same_job_then_nearest() -> None:
    locations = _locations(
        {
            "Aaa": {"backup": {"Main": raw_backup_task(repository="/backups/App")}},
            "App": {
                "backup": {"Main": raw_backup_task(repository="/backups/App")},
                "rclone": {"Off": raw_rclone_task(source="/backups/App", target="Dav:App")},
            },
            "Second": {"rclone": {"Hop": raw_rclone_task(source="Dav:App", target="S3:App")}},
        }
    )

    assert locations["rclone:Dav:App"].backups == (("App", "Main"), ("Aaa", "Main"))
    assert locations["rclone:Dav:App"].repository == "rclone:Dav:App"
    # Ueber mehrere Aufgaben hinweg erreichbar.
    assert locations["rclone:S3:App"].backups == (("Aaa", "Main"), ("App", "Main"))


def test_endpoint_comparison_does_not_need_existing_paths() -> None:
    assert endpoint_is_repository("/missing/x/../repo", "/missing/repo")
    assert endpoint_is_repository("Dav:/a", "rclone:Dav:/a")
    # Possible aliases must keep the protection against a deleting sync.
    assert endpoint_is_repository("Dav:/a", "rclone:Dav:a")
    assert not endpoint_is_repository("Dav:/a", "/a")


def test_remote_locations_are_distinct_but_share_a_lock() -> None:
    for path in ("backup", "backup/data", ""):
        relative, absolute = f"remote:{path}", f"remote:/{path}"
        assert location_key(relative) == f"rclone:{relative}"
        assert location_key(absolute) == f"rclone:{absolute}"
        assert resource_for_rclone_endpoint(relative) == resource_for_repository(
            f"rclone:{absolute}"
        )
    options = "rclone:nas,key_file=/config/id:"
    assert location_key(f"{options}/backup/") == f"{options}/backup"
    assert location_key(f"{options}backup") == f"{options}backup"
    assert location_key("rclone:remote:/backup/") == "rclone:remote:/backup"
    assert location_key("remote:/backup/./data") == "rclone:remote:/backup/data"
