"""Library exports (`selection.source: library`) against the in-memory Immich API."""

from __future__ import annotations

from dataclasses import replace
import logging
from pathlib import Path
import sqlite3

import httpx
import pytest

from fake_immich_server import FakeAlbum, FakeAsset, FakeImmichServer
from immich_album_exporter import __main__ as cli
from immich_album_exporter.config import AppConfig, BehaviorConfig, ImmichConfig, PathsConfig, PollConfig, SelectionConfig, TemplateConfig
from immich_album_exporter.immich_client import ImmichClient
from immich_album_exporter.importer import LIBRARY_SCOPE_ID, AlbumImporter, SyncSummary
from immich_album_exporter.state import StateStore
from immich_album_exporter.template import TemplateRenderer


YEAR = "{{ asset_date.strftime('%Y') }}"
STEM = "{{ original_stem }}{{ collision_suffix }}{{ ext }}"


def photo(asset_id: str, taken: str = "2024-06-01T12:00:00Z", **kwargs) -> FakeAsset:
    return FakeAsset(id=asset_id, original_file_name=f"{asset_id}.jpg", file_created_at=taken, **kwargs)


def config(tmp_path: Path, *, source: str = "library", asset_folder: str | None = YEAR, **selection) -> AppConfig:
    return AppConfig(
        immich=ImmichConfig(base_url="http://immich/api", api_key="secret"),
        selection=SelectionConfig(source=source, mode="owned", **selection),
        poll=PollConfig(interval_seconds=60),
        paths=PathsConfig(target_root=tmp_path / "target", state_db_path=tmp_path / "state.db"),
        templates=TemplateConfig(asset_folder=asset_folder, filename=STEM),
        behavior=BehaviorConfig(collision_policy="append", deduplication_mode="global"),
    )


def run(tmp_path: Path, server: FakeImmichServer, app_config: AppConfig | None = None, **client_kwargs) -> SyncSummary:
    app_config = app_config or config(tmp_path)
    client = ImmichClient("http://immich/api", api_key="secret", transport=server.transport(), **client_kwargs)
    state = StateStore(app_config.paths.state_db_path)
    renderer = TemplateRenderer(
        app_config.templates.folder, app_config.templates.filename, asset_folder_template=app_config.templates.asset_folder
    )
    try:
        return AlbumImporter(app_config, client, state, renderer).run_once()
    finally:
        state.close()
        client.close()


def exported(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def downloads(server: FakeImmichServer) -> list[str]:
    return [r.url.path.split("/")[-2] for r in server.requests if r.url.path.endswith("/original")]


def test_exports_owned_assets_outside_albums_once_and_skips_partner_assets(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.partner_ids = {"partner"}
    in_two_albums = photo("in-two-albums")
    server.add_album(FakeAlbum("album-a", "A", "user-1"), [in_two_albums])
    server.add_album(FakeAlbum("album-b", "B", "user-1"), [in_two_albums])
    server.add_assets([
        photo("no-album", "2023-03-01T08:00:00Z"),
        photo("archived", "2022-01-01T08:00:00Z", visibility="archive"),
        photo("partner-photo", owner_id="partner"),
        photo("live-video", visibility="hidden"),
        photo("trashed", deleted_at="2026-01-01T00:00:00Z"),
    ])

    summary = run(tmp_path, server)

    assert exported(tmp_path / "target") == {
        "2022/archived.jpg": b"archived",
        "2023/no-album.jpg": b"no-album",
        "2024/in-two-albums.jpg": b"in-two-albums",
    }
    assert (summary.assets_imported, summary.assets_not_owned, summary.assets_failed) == (3, 1, 0)
    assert summary.succeeded
    assert "partner-photo" not in downloads(server)
    assert not any(r.url.path.endswith("/albums") for r in server.requests)


def test_asset_without_owner_is_skipped_and_reported(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    server = FakeImmichServer()
    server.add_assets([photo("mine"), photo("unknown", owner_id=None)])

    with caplog.at_level(logging.WARNING):
        summary = run(tmp_path, server)

    assert (summary.assets_imported, summary.assets_unverified) == (1, 1)
    assert "unknown" not in downloads(server)
    assert "did not report its owner" in caplog.text
    assert "unverified_owner=1" in caplog.text


def test_two_profiles_with_different_keys_export_only_their_own_assets(tmp_path: Path, httpx_mock) -> None:
    server = FakeImmichServer()
    server.api_keys = {"juliane-key": "juliane", "vincent-key": "vincent"}
    server.add_assets([photo("j1", owner_id="juliane"), photo("j2", owner_id="juliane"), photo("v1", owner_id="vincent")])
    httpx_mock.add_callback(server._handle, is_reusable=True)
    config_path = tmp_path / "config.yml"
    config_path.write_text(f"""\
immich: {{ base_url: 'http://immich/api' }}
paths:
  state_db_path: '{tmp_path / 'state.db'}'
selection: {{ source: library }}
templates:
  asset_folder: "{YEAR}"
  filename: "{STEM}"
users:
  - name: juliane.kluge
    immich: {{ api_key: juliane-key, access_token: null }}
    paths: {{ target_root: '{tmp_path / 'juliane'}' }}
  - name: vincent
    immich: {{ api_key: vincent-key }}
    paths: {{ target_root: '{tmp_path / 'vincent'}' }}
""", encoding="utf-8")

    assert cli.main(["sync-once", "--config", str(config_path)]) == 0

    assert exported(tmp_path / "juliane") == {"2024/j1.jpg": b"j1", "2024/j2.jpg": b"j2"}
    assert exported(tmp_path / "vincent") == {"2024/v1.jpg": b"v1"}


def test_switching_from_album_to_library_reuses_files_and_adds_missing_assets(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("album-a", "Trip", "user-1", created_at="2024-06-01T00:00:00Z"), [photo("in-album")])
    server.add_assets([photo("outside")])
    album_config = config(tmp_path, source="albums", asset_folder=None)

    run(tmp_path, server, album_config)
    before = exported(tmp_path / "target")
    assert before == {"2024/2024-06-01 Trip/in-album.jpg": b"in-album"}

    server.requests.clear()
    switched = run(tmp_path, server)
    again = run(tmp_path, server)

    assert exported(tmp_path / "target") == {**before, "2024/outside.jpg": b"outside"}
    assert downloads(server) == ["outside"]
    assert (switched.assets_imported, switched.assets_skipped) == (1, 1)
    assert (again.assets_imported, again.assets_skipped) == (0, 2)

    # Switching back to albums copies nothing either.
    server.requests.clear()
    back = run(tmp_path, server, album_config)
    assert (back.assets_imported, downloads(server)) == (0, [])


def test_switching_with_album_deduplication_still_reuses_album_exports(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("album-a", "Trip", "user-1"), [photo("in-album")])
    album_config = config(tmp_path, source="albums")
    album_config = replace(album_config, behavior=replace(album_config.behavior, deduplication_mode="album"))
    run(tmp_path, server, album_config)

    library_config = replace(config(tmp_path), behavior=album_config.behavior)
    summary = run(tmp_path, server, library_config)

    assert summary.assets_imported == 0
    assert exported(tmp_path / "target") == {"2024/in-album.jpg": b"in-album"}


def test_profile_without_albums_exports_a_multi_page_library(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_assets([photo(f"p{i:02d}", f"2024-06-01T12:00:{i:02d}Z") for i in range(7)])

    summary = run(tmp_path, server, search_page_size=3)

    assert summary.assets_imported == 7
    assert len(exported(tmp_path / "target")) == 7
    assert max(body["page"] for body in server.search_bodies) == 3


def test_failed_page_fails_the_run_without_downloading_and_is_retried(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    server = FakeImmichServer()
    server.add_assets([photo(f"p{i}", f"2024-06-01T12:00:0{i}Z") for i in range(4)])
    server.search_override = lambda body, call: httpx.Response(500) if body["page"] == 2 else None

    with caplog.at_level(logging.ERROR):
        failed = run(tmp_path, server, search_page_size=2)

    assert (failed.succeeded, failed.library_failed, failed.assets_imported) == (False, 1, 0)
    assert downloads(server) == []
    assert "Failed to enumerate the library" in caplog.text

    server.search_override = None
    retried = run(tmp_path, server, search_page_size=2)
    assert (retried.succeeded, retried.assets_imported) == (True, 4)


def test_failed_and_missing_downloads_are_reported_and_retried(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_assets([photo("ok"), photo("flaky", "2023-01-01T00:00:00Z")])
    server.failing_downloads = {"flaky"}

    first = run(tmp_path, server)
    assert (first.assets_imported, first.assets_failed, first.succeeded) == (1, 1, True)

    server.failing_downloads.clear()
    (tmp_path / "target" / "2024" / "ok.jpg").unlink()
    second = run(tmp_path, server)

    assert second.assets_imported == 2
    assert exported(tmp_path / "target") == {"2023/flaky.jpg": b"flaky", "2024/ok.jpg": b"ok"}


def test_assets_leaving_the_library_keep_their_files(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_assets([photo("kept")])
    run(tmp_path, server)

    server.assets["kept"].deleted_at = "2026-01-01T00:00:00Z"
    run(tmp_path, server)

    assert exported(tmp_path / "target") == {"2024/kept.jpg": b"kept"}


def test_user_id_must_match_the_credentials(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_assets([photo("mine")])

    summary = run(tmp_path, server, config(tmp_path, user_id="someone-else"))

    assert (summary.succeeded, summary.library_failed, downloads(server)) == (False, 1, [])


def test_forbidden_library_search_names_library_permissions(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    server = FakeImmichServer()
    server.search_override = lambda body, call: httpx.Response(403, json={"message": "Missing permission"})

    with caplog.at_level(logging.ERROR):
        summary = run(tmp_path, server)

    assert not summary.succeeded
    assert "user.read, asset.read, asset.download" in caplog.text


def test_library_imports_are_recorded_under_the_library_scope(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_assets([photo("mine")])

    run(tmp_path, server)

    with sqlite3.connect(tmp_path / "state.db") as connection:
        rows = connection.execute("SELECT album_id, asset_id, status FROM asset_imports").fetchall()
    assert rows == [(LIBRARY_SCOPE_ID, "mine", "imported")]


def test_switching_reuses_an_older_album_copy_when_the_newest_one_is_missing(tmp_path: Path) -> None:
    server = FakeImmichServer()
    shared = photo("shared")
    server.add_album(FakeAlbum("album-a", "First", "user-1", created_at="2024-01-01T00:00:00Z"), [shared])
    server.add_album(FakeAlbum("album-b", "Second", "user-1", created_at="2024-02-01T00:00:00Z"), [shared])
    album_config = config(tmp_path, source="albums", asset_folder=None)
    album_config = replace(album_config, behavior=replace(album_config.behavior, deduplication_mode="album"))
    run(tmp_path, server, album_config)
    copies = exported(tmp_path / "target")
    assert len(copies) == 2

    with sqlite3.connect(tmp_path / "state.db") as connection:
        newest = connection.execute(
            "SELECT target_relpath FROM asset_imports ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()[0]
    (tmp_path / "target" / newest).unlink()

    server.requests.clear()
    summary = run(tmp_path, server)

    assert (summary.assets_imported, downloads(server)) == (0, [])
    assert len(exported(tmp_path / "target")) == 1


def test_failed_restore_keeps_the_recorded_path_for_the_next_retry(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_assets([photo("restored")])
    run(tmp_path, server)
    original = tmp_path / "target" / "2024" / "restored.jpg"
    original.unlink()

    # A template change must not move the file when it is restored later.
    moved_layout = config(tmp_path, asset_folder="moved/{{ asset_date.strftime('%Y') }}")
    server.failing_downloads = {"restored"}
    failed = run(tmp_path, server, moved_layout)
    assert failed.assets_failed == 1

    server.failing_downloads.clear()
    retried = run(tmp_path, server, moved_layout)

    assert retried.assets_imported == 1
    assert exported(tmp_path / "target") == {"2024/restored.jpg": b"restored"}
