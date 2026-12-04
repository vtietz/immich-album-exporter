from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx

from immich_album_exporter.config import AppConfig, BehaviorConfig, ImmichConfig, PathsConfig, PollConfig, SelectionConfig, TemplateConfig
from immich_album_exporter.exporter import AlbumExporter, SyncRunner
from immich_album_exporter.state import StateStore
from immich_album_exporter.template import TemplateRenderer


TEMPLATES = TemplateConfig()


class FakeImmichClient:
    def __init__(
        self,
        albums: list[dict],
        album_details: dict[str, dict],
        downloads: dict[str, bytes],
        failed_downloads: set[str] | None = None,
    ) -> None:
        self._albums = albums
        self._album_details = album_details
        self._downloads = downloads
        self._failed_downloads = failed_downloads or set()

    def list_albums(self, mode: str) -> list[dict]:
        return list(self._albums)

    def get_album(self, album_id: str) -> dict:
        return self._album_details[album_id]

    def get_album_assets(self, album: dict) -> list[dict]:
        return list(album.get("assets", []))

    def download_asset(self, asset_id: str, destination: Path) -> None:
        if asset_id in self._failed_downloads:
            request = httpx.Request("GET", f"http://unused/assets/{asset_id}/original")
            response = httpx.Response(500, request=request)
            raise httpx.HTTPStatusError("Server error", request=request, response=response)
        destination.write_bytes(self._downloads[asset_id])


def build_config(
    tmp_path: Path,
    collision_policy: str = "append",
    deduplication_mode: str = "global",
    ignored_album_patterns: list[str] | None = None,
) -> AppConfig:
    return AppConfig(
        immich=ImmichConfig(base_url="http://unused", api_key="secret"),
        selection=SelectionConfig(mode="owned_or_shared"),
        poll=PollConfig(interval_seconds=60),
        paths=PathsConfig(target_root=tmp_path / "target", state_db_path=tmp_path / "state.db"),
        templates=TemplateConfig(),
        behavior=BehaviorConfig(
            collision_policy=collision_policy,
            deduplication_mode=deduplication_mode,
            ignored_album_patterns=(ignored_album_patterns if ignored_album_patterns is not None else ["#*"]),
        ),
    )


def test_poll_delay_seconds_uses_fixed_interval(tmp_path: Path) -> None:
    client = FakeImmichClient(albums=[], album_details={}, downloads={})
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(build_config(tmp_path), client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))

    assert exporter._poll_delay_seconds() == 60.0

    state.close()


def test_poll_delay_seconds_uses_cron_expression(tmp_path: Path) -> None:
    config = build_config(tmp_path)
    config.poll = PollConfig(interval_seconds=None, cron="*/10 * * * *")

    client = FakeImmichClient(albums=[], album_details={}, downloads={})
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(config, client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))

    now = datetime(2026, 5, 9, 10, 3, 15, tzinfo=UTC)
    assert exporter._poll_delay_seconds(now=now) == 405.0

    state.close()


def test_exporter_freezes_album_directory_after_rename(tmp_path: Path) -> None:
    first_album = {
        "id": "album-1",
        "albumName": "2026-01-24 Winter Trip",
        "ownerId": "user-1",
        "startDate": "2026-01-24T09:15:04Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "IMG_0001.JPG", "fileCreatedAt": "2026-01-24T09:15:04Z"},
        ],
    }
    renamed_album = {
        "id": "album-1",
        "albumName": "Renamed Album",
        "ownerId": "user-1",
        "startDate": "2026-01-24T09:15:04Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "IMG_0001.JPG", "fileCreatedAt": "2026-01-24T09:15:04Z"},
            {"id": "asset-2", "originalFileName": "IMG_0002.JPG", "fileCreatedAt": "2026-01-24T09:16:04Z"},
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}],
        album_details={"album-1": first_album},
        downloads={"asset-1": b"first", "asset-2": b"second"},
    )
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(build_config(tmp_path), client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))

    exporter.run_once()

    client._album_details["album-1"] = renamed_album
    exporter.run_once()

    expected_root = tmp_path / "target" / "2026" / "2026-01-24 Winter Trip"
    assert (expected_root / "20260124_091504.jpg").exists()
    assert (expected_root / "20260124_091604.jpg").exists()

    state.close()


def test_exporter_appends_on_filename_collision(tmp_path: Path) -> None:
    album = {
        "id": "album-1",
        "albumName": "Collision Test",
        "ownerId": "user-1",
        "startDate": "2026-01-24T09:15:04Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "IMG_0001.JPG", "fileCreatedAt": "2026-01-24T09:15:04Z"},
            {"id": "asset-2", "originalFileName": "IMG_0002.JPG", "fileCreatedAt": "2026-01-24T09:15:04Z"},
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}],
        album_details={"album-1": album},
        downloads={"asset-1": b"one", "asset-2": b"two"},
    )
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(build_config(tmp_path, collision_policy="append"), client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))

    exporter.run_once()

    target_dir = tmp_path / "target" / "2026" / "2026-01-24 Collision Test"
    assert (target_dir / "20260124_091504.jpg").exists()
    assert (target_dir / "20260124_091504_01.jpg").exists()

    state.close()


def test_exporter_second_run_skips_existing_asset_without_duplicate_file(tmp_path: Path) -> None:
    album = {
        "id": "album-1",
        "albumName": "Idempotent Import",
        "ownerId": "user-1",
        "startDate": "2026-04-02T22:05:46Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "20260402_220546.mp4", "fileCreatedAt": "2026-04-02T22:05:46Z"},
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}],
        album_details={"album-1": album},
        downloads={"asset-1": b"video-content"},
    )
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(build_config(tmp_path, collision_policy="append"), client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))

    exporter.run_once()
    exporter.run_once()

    target_dir = tmp_path / "target" / "2026" / "2026-04-02 Idempotent Import"
    assert (target_dir / "20260402_220546.mp4").exists()
    assert not (target_dir / "20260402_220546_01.mp4").exists()

    state.close()


def test_exporter_deduplicates_same_asset_across_albums(tmp_path: Path) -> None:
    album_one = {
        "id": "album-1",
        "albumName": "2026-04-02 Ostern",
        "ownerId": "user-1",
        "startDate": "2026-04-02T22:05:46Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "20260402_220546.mp4", "fileCreatedAt": "2026-04-02T22:05:46Z"},
        ],
    }
    album_two = {
        "id": "album-2",
        "albumName": "2026-04-02 Ostern",
        "ownerId": "user-1",
        "startDate": "2026-04-02T22:05:46Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "20260402_220546.mp4", "fileCreatedAt": "2026-04-02T22:05:46Z"},
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}, {"id": "album-2"}],
        album_details={"album-1": album_one, "album-2": album_two},
        downloads={"asset-1": b"video-content"},
    )
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(build_config(tmp_path, collision_policy="append"), client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))

    summary = exporter.run_once()

    target_dir = tmp_path / "target" / "2026" / "2026-04-02 Ostern"
    assert (target_dir / "20260402_220546.mp4").exists()
    assert not (target_dir / "20260402_220546_01.mp4").exists()
    assert summary.assets_imported == 1
    assert summary.assets_skipped == 1

    second_record = state.get_asset_import("album-2", "asset-1")
    assert second_record is not None
    assert second_record.status == "skipped_existing_asset"

    state.close()


def test_exporter_album_mode_allows_same_asset_id_in_different_albums(tmp_path: Path) -> None:
    album_one = {
        "id": "album-1",
        "albumName": "2026-04-02 Ostern A",
        "ownerId": "user-1",
        "startDate": "2026-04-02T22:05:46Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "20260402_220546.mp4", "fileCreatedAt": "2026-04-02T22:05:46Z"},
        ],
    }
    album_two = {
        "id": "album-2",
        "albumName": "2026-04-02 Ostern B",
        "ownerId": "user-1",
        "startDate": "2026-04-02T22:05:46Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "20260402_220546.mp4", "fileCreatedAt": "2026-04-02T22:05:46Z"},
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}, {"id": "album-2"}],
        album_details={"album-1": album_one, "album-2": album_two},
        downloads={"asset-1": b"video-content"},
    )
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(
        build_config(tmp_path, collision_policy="append", deduplication_mode="album"),
        client,
        state,
        TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename),
    )

    summary = exporter.run_once()

    assert (tmp_path / "target" / "2026" / "2026-04-02 Ostern A" / "20260402_220546.mp4").exists()
    assert (tmp_path / "target" / "2026" / "2026-04-02 Ostern B" / "20260402_220546.mp4").exists()
    assert summary.assets_imported == 2
    assert summary.assets_skipped == 0

    state.close()


def test_exporter_none_mode_reimports_same_asset_on_second_run(tmp_path: Path) -> None:
    album = {
        "id": "album-1",
        "albumName": "No Dedupe",
        "ownerId": "user-1",
        "startDate": "2026-04-02T22:05:46Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "20260402_220546.mp4", "fileCreatedAt": "2026-04-02T22:05:46Z"},
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}],
        album_details={"album-1": album},
        downloads={"asset-1": b"video-content"},
    )
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(
        build_config(tmp_path, collision_policy="append", deduplication_mode="none"),
        client,
        state,
        TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename),
    )

    exporter.run_once()
    exporter.run_once()

    target_dir = tmp_path / "target" / "2026" / "2026-04-02 No Dedupe"
    assert (target_dir / "20260402_220546.mp4").exists()
    assert (target_dir / "20260402_220546_01.mp4").exists()

    state.close()


def test_exporter_skips_albums_created_before_selection_start_date(tmp_path: Path) -> None:
    old_album = {
        "id": "album-1",
        "albumName": "Old Album",
        "ownerId": "user-1",
        "createdAt": "2025-12-31T23:59:59Z",
        "startDate": "2025-12-31T23:59:59Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "IMG_0001.JPG", "fileCreatedAt": "2026-01-24T09:15:04Z"},
        ],
    }
    new_album = {
        "id": "album-2",
        "albumName": "New Album",
        "ownerId": "user-1",
        "createdAt": "2026-01-01T00:00:00Z",
        "startDate": "2026-01-01T00:00:00Z",
        "assets": [
            {"id": "asset-2", "originalFileName": "IMG_0002.JPG", "fileCreatedAt": "2026-01-24T09:16:04Z"},
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}, {"id": "album-2"}],
        album_details={"album-1": old_album, "album-2": new_album},
        downloads={"asset-1": b"old", "asset-2": b"new"},
    )
    state = StateStore(tmp_path / "state.db")
    config = build_config(tmp_path)
    config.selection.start_date = datetime(2026, 1, 1, tzinfo=UTC)
    exporter = AlbumExporter(config, client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))

    summary = exporter.run_once()

    assert summary.albums_seen == 1
    assert summary.assets_imported == 1
    assert not (tmp_path / "target" / "2025" / "2025-12-31 Old Album").exists()
    assert (tmp_path / "target" / "2026" / "2026-01-01 New Album" / "20260124_091604.jpg").exists()

    state.close()


def test_exporter_skips_asset_on_download_http_error(tmp_path: Path) -> None:
    album = {
        "id": "album-1",
        "albumName": "Flaky Download",
        "ownerId": "user-1",
        "startDate": "2026-01-24T09:15:04Z",
        "assets": [
            {"id": "asset-fail", "originalFileName": "IMG_0001.JPG", "fileCreatedAt": "2026-01-24T09:15:04Z"},
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}],
        album_details={"album-1": album},
        downloads={"asset-fail": b""},
        failed_downloads={"asset-fail"},
    )
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(build_config(tmp_path), client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))

    summary = exporter.run_once()

    assert summary.assets_imported == 0
    assert (summary.assets_skipped, summary.assets_failed) == (0, 1)
    # A failed download is reported but does not fail the run; it is retried next time.
    assert summary.succeeded
    assert not (tmp_path / "target" / "2026" / "2026-01-24 Flaky Download" / "20260124_091504.jpg").exists()

    record = state.get_asset_import("album-1", "asset-fail")
    assert record is not None
    assert record.status == "skipped_download_http_500"

    state.close()


def test_exporter_skips_deleted_asset_without_download(tmp_path: Path) -> None:
    album = {
        "id": "album-1",
        "albumName": "Deleted Asset",
        "ownerId": "user-1",
        "startDate": "2026-01-24T09:15:04Z",
        "assets": [
            {
                "id": "asset-deleted",
                "originalFileName": "IMG_0001.JPG",
                "fileCreatedAt": "2026-01-24T09:15:04Z",
                "deletedAt": "2026-05-04T18:00:24Z",
            },
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}],
        album_details={"album-1": album},
        downloads={},
    )
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(build_config(tmp_path), client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))

    summary = exporter.run_once()

    assert summary.assets_imported == 0
    assert summary.assets_skipped == 1

    record = state.get_asset_import("album-1", "asset-deleted")
    assert record is not None
    assert record.status == "skipped_deleted_asset"

    state.close()


def test_exporter_ignores_albums_matching_default_hash_pattern(tmp_path: Path) -> None:
    ignored_album = {
        "id": "album-1",
        "albumName": "#Private",
        "ownerId": "user-1",
        "startDate": "2026-01-24T09:15:04Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "IMG_0001.JPG", "fileCreatedAt": "2026-01-24T09:15:04Z"},
        ],
    }
    visible_album = {
        "id": "album-2",
        "albumName": "Public Album",
        "ownerId": "user-1",
        "startDate": "2026-01-24T09:15:04Z",
        "assets": [
            {"id": "asset-2", "originalFileName": "IMG_0002.JPG", "fileCreatedAt": "2026-01-24T09:16:04Z"},
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}, {"id": "album-2"}],
        album_details={"album-1": ignored_album, "album-2": visible_album},
        downloads={"asset-1": b"ignored", "asset-2": b"visible"},
    )
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(build_config(tmp_path), client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))

    summary = exporter.run_once()

    assert summary.albums_seen == 1
    assert summary.assets_imported == 1
    assert not (tmp_path / "target" / "2026" / "2026-01-24 #Private").exists()
    assert (tmp_path / "target" / "2026" / "2026-01-24 Public Album" / "20260124_091604.jpg").exists()

    state.close()


def test_exporter_processes_hash_album_when_ignored_patterns_empty(tmp_path: Path) -> None:
    album = {
        "id": "album-1",
        "albumName": "#Private",
        "ownerId": "user-1",
        "startDate": "2026-01-24T09:15:04Z",
        "assets": [
            {"id": "asset-1", "originalFileName": "IMG_0001.JPG", "fileCreatedAt": "2026-01-24T09:15:04Z"},
        ],
    }

    client = FakeImmichClient(
        albums=[{"id": "album-1"}],
        album_details={"album-1": album},
        downloads={"asset-1": b"included"},
    )
    state = StateStore(tmp_path / "state.db")
    exporter = AlbumExporter(
        build_config(tmp_path, ignored_album_patterns=[]),
        client,
        state,
        TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename),
    )

    summary = exporter.run_once()

    assert summary.albums_seen == 1
    assert summary.assets_imported == 1
    assert (tmp_path / "target" / "2026" / "2026-01-24 #Private" / "20260124_091504.jpg").exists()

    state.close()


def _named_exporter(tmp_path: Path, name: str, client: FakeImmichClient) -> tuple[AlbumExporter, StateStore]:
    config = build_config(tmp_path)
    config.name = name
    config.paths = PathsConfig(target_root=tmp_path / "target" / name, state_db_path=tmp_path / "state.db")
    state = StateStore(config.paths.state_db_path, profile=name)
    exporter = AlbumExporter(config, client, state, TemplateRenderer(TEMPLATES.folder, TEMPLATES.filename))
    return exporter, state


def test_runner_exports_shared_album_completely_for_each_user(tmp_path: Path) -> None:
    album = {
        "id": "album-1",
        "albumName": "Shared",
        "createdAt": "2026-01-24T09:15:04Z",
        "assets": [{"id": "asset-1", "originalFileName": "a.jpg", "fileCreatedAt": "2026-01-24T09:15:04Z"}],
    }
    client = FakeImmichClient(albums=[album], album_details={"album-1": album}, downloads={"asset-1": b"x"})
    alice, alice_state = _named_exporter(tmp_path, "alice", client)
    bob, bob_state = _named_exporter(tmp_path, "bob", client)

    runner = SyncRunner([alice, bob], PollConfig(interval_seconds=60), [alice_state, bob_state])

    assert runner.run_once() is True
    for name in ("alice", "bob"):
        files = list((tmp_path / "target" / name).rglob("*.jpg"))
        assert len(files) == 1
        assert files[0].read_bytes() == b"x"

    # Second run is idempotent per user.
    assert runner.run_once() is True
    assert len(list((tmp_path / "target").rglob("*.jpg"))) == 2

    runner.close()


class _ExplodingClient(FakeImmichClient):
    def list_albums(self, mode: str) -> list[dict]:
        request = httpx.Request("GET", "http://unused/albums")
        raise httpx.HTTPStatusError("denied", request=request, response=httpx.Response(401, request=request))


def test_runner_isolates_failing_user(tmp_path: Path) -> None:
    album = {
        "id": "album-1",
        "albumName": "Mine",
        "createdAt": "2026-01-24T09:15:04Z",
        "assets": [{"id": "asset-1", "originalFileName": "a.jpg", "fileCreatedAt": "2026-01-24T09:15:04Z"}],
    }
    good_client = FakeImmichClient(albums=[album], album_details={"album-1": album}, downloads={"asset-1": b"x"})
    broken, broken_state = _named_exporter(tmp_path, "broken", _ExplodingClient([], {}, {}))
    good, good_state = _named_exporter(tmp_path, "good", good_client)

    runner = SyncRunner([broken, good], PollConfig(interval_seconds=60), [broken_state, good_state])

    assert runner.run_once() is False
    assert len(list((tmp_path / "target" / "good").rglob("*.jpg"))) == 1

    runner.close()
