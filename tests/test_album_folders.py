"""Library exports with album folders (`selection.album_folders`) and `migrate-layout`."""

from __future__ import annotations

from dataclasses import replace
import errno
import logging
import os
from pathlib import Path
import sqlite3

import httpx
import pytest

from fake_immich_server import FakeAlbum, FakeImmichServer
from immich_album_exporter import __main__ as cli, moves
from immich_album_exporter.album_folders import EligibleAlbum, choose_album
from immich_album_exporter.config import AlbumFoldersConfig, AppConfig
from immich_album_exporter.immich_client import ImmichClient
from immich_album_exporter.importer import LIBRARY_SCOPE_ID, AlbumImporter, SyncSummary
from immich_album_exporter.migration import MigrationSummary, migrate_layout
from immich_album_exporter.state import StateStore
from immich_album_exporter.template import TemplateRenderer
from test_library_export import STEM, YEAR, config, downloads, exported, photo


ALBUM_LAYOUT = YEAR + "/{{ album_folder }}"


def album_config(tmp_path: Path, *, priority: list[str] | None = None, include_shared: bool = False, **kwargs) -> AppConfig:
    folders = AlbumFoldersConfig(enabled=True, include_shared=include_shared, priority=priority or [])
    return config(tmp_path, asset_folder=ALBUM_LAYOUT, album_folders=folders, **kwargs)


def build(tmp_path: Path, server: FakeImmichServer, app_config: AppConfig) -> tuple[AlbumImporter, StateStore, ImmichClient]:
    client = ImmichClient("http://immich/api", api_key="secret", transport=server.transport())
    state = StateStore(app_config.paths.state_db_path)
    renderer = TemplateRenderer(
        app_config.templates.folder, app_config.templates.filename, asset_folder_template=app_config.templates.asset_folder
    )
    return AlbumImporter(app_config, client, state, renderer), state, client


def run(tmp_path: Path, server: FakeImmichServer, app_config: AppConfig) -> SyncSummary:
    importer, state, client = build(tmp_path, server, app_config)
    try:
        return importer.run_once()
    finally:
        state.close()
        client.close()


def migrate(tmp_path: Path, server: FakeImmichServer, app_config: AppConfig, *, apply: bool) -> MigrationSummary:
    importer, state, client = build(tmp_path, server, app_config)
    try:
        return migrate_layout(importer, state, apply=apply)
    finally:
        state.close()
        client.close()


def tracked_paths(tmp_path: Path) -> dict[str, str]:
    with sqlite3.connect(tmp_path / "state.db") as connection:
        rows = connection.execute(
            "SELECT asset_id, target_relpath FROM asset_imports WHERE album_id = ?", (LIBRARY_SCOPE_ID,)
        ).fetchall()
    return dict(rows)


# -- export ----------------------------------------------------------------------------


def test_assets_go_to_their_album_folder_or_no_album(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-shots", "Screenshots", "user-1"), [photo("shot")])
    server.add_assets([photo("loose", "2023-02-01T00:00:00Z")])

    summary = run(tmp_path, server, album_config(tmp_path))

    assert summary.succeeded
    assert exported(tmp_path / "target") == {
        "2024/Screenshots/shot.jpg": b"shot",
        "2023/No Album/loose.jpg": b"loose",
    }


def test_asset_in_two_albums_is_exported_once_by_priority_and_stays_put(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.partner_ids = {"partner"}
    both = photo("both")
    server.add_album(FakeAlbum("a-holiday", "Holiday", "user-1"), [both])
    server.add_album(FakeAlbum("a-camera", "Camera", "user-1"), [both, photo("partner-photo", owner_id="partner")])
    app_config = album_config(tmp_path, priority=["Screenshots", "camera"])

    first = run(tmp_path, server, app_config)
    server.requests.clear()
    second = run(tmp_path, server, app_config)

    assert exported(tmp_path / "target") == {"2024/Camera/both.jpg": b"both"}
    assert (first.assets_imported, first.assets_not_owned) == (1, 1)
    assert (second.assets_imported, second.assets_skipped, downloads(server)) == (0, 1, [])
    assert "partner-photo" not in downloads(server)


def test_tie_breaker_without_priority_is_name_then_id() -> None:
    albums = [EligibleAlbum("id-b", "trip"), EligibleAlbum("id-c", "Beach"), EligibleAlbum("id-a", "Trip")]
    assert choose_album(albums, []).id == "id-c"
    assert choose_album(albums, ["TRIP"]).id == "id-a"
    assert choose_album(list(reversed(albums)), ["TRIP"]).id == "id-a"


def test_album_names_are_sanitized_for_the_filesystem(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-1", "Kids: 2024/25 ", "user-1"), [photo("p")])
    server.add_album(FakeAlbum("a-2", "..", "user-1"), [photo("q")])

    run(tmp_path, server, album_config(tmp_path))

    assert set(exported(tmp_path / "target")) == {"2024/Kids 2024 25/p.jpg", "2024/untitled/q.jpg"}


def test_shared_albums_are_used_only_when_enabled_and_ignored_albums_never(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-family", "Family", "juliane", member_ids=["user-1"]), [photo("mine-in-shared")])
    server.add_album(FakeAlbum("a-private", "#private", "user-1"), [photo("hidden-album")])

    run(tmp_path, server, album_config(tmp_path))
    assert set(exported(tmp_path / "target")) == {
        "2024/No Album/mine-in-shared.jpg",
        "2024/No Album/hidden-album.jpg",
    }

    other = tmp_path / "shared"
    other.mkdir()
    run(other, server, album_config(other, include_shared=True))
    assert set(exported(other / "target")) == {
        "2024/Family/mine-in-shared.jpg",
        "2024/No Album/hidden-album.jpg",
    }


def test_failed_album_lookup_exports_nothing_and_is_retried(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-shots", "Screenshots", "user-1"), [photo("shot")])
    server.add_assets([photo("loose")])
    server.search_override = lambda body, call: httpx.Response(403) if body.get("albumIds") else None

    with caplog.at_level(logging.ERROR):
        failed = run(tmp_path, server, album_config(tmp_path))

    assert (failed.succeeded, failed.library_failed, failed.assets_imported) == (False, 1, 0)
    assert downloads(server) == []
    assert "Failed to look up album memberships" in caplog.text
    assert "album.read" in caplog.text

    server.search_override = None
    retried = run(tmp_path, server, album_config(tmp_path))
    assert retried.succeeded
    assert set(exported(tmp_path / "target")) == {"2024/Screenshots/shot.jpg", "2024/No Album/loose.jpg"}


def test_two_profiles_use_the_same_layout_with_separate_keys(tmp_path: Path, httpx_mock) -> None:
    server = FakeImmichServer()
    server.api_keys = {"juliane-key": "juliane", "vincent-key": "vincent"}
    server.add_album(FakeAlbum("j-cam", "Camera", "juliane"), [photo("j1", owner_id="juliane")])
    server.add_album(FakeAlbum("v-shots", "Screenshots", "vincent"), [photo("v1", owner_id="vincent")])
    server.add_assets([photo("j2", owner_id="juliane"), photo("v2", owner_id="vincent")])
    httpx_mock.add_callback(server._handle, is_reusable=True)
    config_path = tmp_path / "config.yml"
    config_path.write_text(f"""\
immich: {{ base_url: 'http://immich/api' }}
paths:
  state_db_path: '{tmp_path / 'state.db'}'
selection:
  source: library
  album_folders: {{ enabled: true, priority: [Camera, Screenshots] }}
templates:
  filename: "{STEM}"
users:
  - name: juliane
    immich: {{ api_key: juliane-key }}
    paths: {{ target_root: '{tmp_path / 'juliane'}' }}
  - name: vincent
    immich: {{ api_key: vincent-key }}
    paths: {{ target_root: '{tmp_path / 'vincent'}' }}
""", encoding="utf-8")

    assert cli.main(["sync-once", "--config", str(config_path)]) == 0
    assert cli.main(["sync-once", "--config", str(config_path)]) == 0

    assert exported(tmp_path / "juliane") == {"2024/Camera/j1.jpg": b"j1", "2024/No Album/j2.jpg": b"j2"}
    assert exported(tmp_path / "vincent") == {"2024/Screenshots/v1.jpg": b"v1", "2024/No Album/v2.jpg": b"v2"}
    assert sorted(downloads(server)) == ["j1", "j2", "v1", "v2"]


# -- existing exports and migration ------------------------------------------------------


def year_only_then_album_layout(tmp_path: Path, server: FakeImmichServer) -> AppConfig:
    """Export with the year-only layout, then switch the profile to album folders."""
    run(tmp_path, server, config(tmp_path))
    return album_config(tmp_path, priority=["Camera"])


def test_existing_exports_keep_their_paths_by_default(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-cam", "Camera", "user-1"), [photo("old")])
    app_config = year_only_then_album_layout(tmp_path, server)
    server.add_assets([photo("new")])

    server.requests.clear()
    run(tmp_path, server, app_config)

    assert set(exported(tmp_path / "target")) == {"2024/old.jpg", "2024/No Album/new.jpg"}
    assert downloads(server) == ["new"]


def test_migration_preview_changes_nothing_and_apply_moves_without_downloading(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-cam", "Camera", "user-1"), [photo("cam")])
    server.add_assets([photo("loose")])
    app_config = year_only_then_album_layout(tmp_path, server)
    # Occupy the destination of `loose` to provoke a collision.
    (tmp_path / "target" / "2024" / "No Album").mkdir(parents=True)
    (tmp_path / "target" / "2024" / "No Album" / "loose.jpg").write_bytes(b"someone else's file")
    before = exported(tmp_path / "target")

    preview = migrate(tmp_path, server, app_config, apply=False)

    assert exported(tmp_path / "target") == before
    assert (preview.moved, preview.collisions, preview.left_in_place) == (2, 1, 0)

    server.requests.clear()
    applied = migrate(tmp_path, server, app_config, apply=True)

    assert applied.succeeded and applied.moved == 2
    assert exported(tmp_path / "target") == {
        "2024/Camera/cam.jpg": b"cam",
        "2024/No Album/loose.jpg": b"someone else's file",
        "2024/No Album/loose_01.jpg": b"loose",
    }
    assert tracked_paths(tmp_path) == {"cam": "2024/Camera/cam.jpg", "loose": "2024/No Album/loose_01.jpg"}
    assert downloads(server) == []

    again = migrate(tmp_path, server, app_config, apply=True)
    after_sync = run(tmp_path, server, app_config)
    assert (again.moved, again.in_place) == (0, 2)
    assert (after_sync.assets_imported, downloads(server)) == (0, [])


def test_collision_with_skip_policy_leaves_the_file_in_place(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_assets([photo("loose")])
    app_config = year_only_then_album_layout(tmp_path, server)
    app_config = replace(app_config, behavior=replace(app_config.behavior, collision_policy="skip"))
    (tmp_path / "target" / "2024" / "No Album").mkdir(parents=True)
    (tmp_path / "target" / "2024" / "No Album" / "loose.jpg").write_bytes(b"other")

    summary = migrate(tmp_path, server, app_config, apply=True)

    assert (summary.moved, summary.left_in_place) == (0, 1)
    assert (tmp_path / "target" / "2024" / "loose.jpg").read_bytes() == b"loose"


def test_migration_moves_album_exports_from_a_switched_profile_and_removes_empty_folders(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-cam", "Camera", "user-1", created_at="2024-06-01T00:00:00Z"), [photo("cam")])
    run(tmp_path, server, config(tmp_path, source="albums", asset_folder=None))
    assert set(exported(tmp_path / "target")) == {"2024/2024-06-01 Camera/cam.jpg"}

    migrate(tmp_path, server, album_config(tmp_path), apply=True)

    assert set(exported(tmp_path / "target")) == {"2024/Camera/cam.jpg"}
    assert not (tmp_path / "target" / "2024" / "2024-06-01 Camera").exists()
    with sqlite3.connect(tmp_path / "state.db") as connection:
        paths = {row[0] for row in connection.execute("SELECT target_relpath FROM asset_imports")}
    assert paths == {"2024/Camera/cam.jpg"}


@pytest.mark.parametrize("stage", ["before_move", "after_link", "after_move"])
def test_interrupted_migration_resumes_without_loss_or_duplicates(tmp_path: Path, stage: str) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-cam", "Camera", "user-1"), [photo("cam")])
    app_config = year_only_then_album_layout(tmp_path, server)
    old = tmp_path / "target" / "2024" / "cam.jpg"
    new = tmp_path / "target" / "2024" / "Camera" / "cam.jpg"

    # Simulate a crash: the journal entry was written, the file is in some state.
    state = StateStore(app_config.paths.state_db_path)
    state.begin_move("cam", "2024/cam.jpg", "2024/Camera/cam.jpg")
    state.close()
    if stage != "before_move":
        new.parent.mkdir(parents=True)
        os.link(old, new)
    if stage == "after_move":
        old.unlink()

    server.requests.clear()
    preview = migrate(tmp_path, server, app_config, apply=False)
    assert preview.resumed == 1

    # Either a resumed migration or a plain sync finishes the move.
    summary = run(tmp_path, server, app_config)

    assert summary.assets_imported == 0
    assert exported(tmp_path / "target") == {"2024/Camera/cam.jpg": b"cam"}
    assert tracked_paths(tmp_path) == {"cam": "2024/Camera/cam.jpg"}
    assert downloads(server) == []
    with sqlite3.connect(tmp_path / "state.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM layout_moves").fetchone()[0] == 0


def test_migration_with_failed_album_lookup_moves_nothing(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-cam", "Camera", "user-1"), [photo("cam")])
    app_config = year_only_then_album_layout(tmp_path, server)
    server.search_override = lambda body, call: httpx.Response(500) if body.get("albumIds") else None

    summary = migrate(tmp_path, server, app_config, apply=True)

    assert (summary.succeeded, summary.moved) == (False, 0)
    assert set(exported(tmp_path / "target")) == {"2024/cam.jpg"}


def test_migrate_layout_cli_previews_by_default(tmp_path: Path, httpx_mock) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-cam", "Camera", "user-1"), [photo("cam")])
    httpx_mock.add_callback(server._handle, is_reusable=True)
    config_path = tmp_path / "config.yml"
    body = f"""\
immich: {{ base_url: 'http://immich/api', api_key: secret }}
paths: {{ target_root: '{tmp_path / 'target'}', state_db_path: '{tmp_path / 'state.db'}' }}
selection: {{ source: library }}
templates: {{ asset_folder: "{YEAR}", filename: "{STEM}" }}
"""
    config_path.write_text(body, encoding="utf-8")
    assert cli.main(["sync-once", "--config", str(config_path)]) == 0

    config_path.write_text(
        body.replace(f'asset_folder: "{YEAR}", ', "")
        .replace("selection: { source: library }", "selection: { source: library, album_folders: { enabled: true } }"),
        encoding="utf-8",
    )
    assert cli.main(["migrate-layout", "--config", str(config_path)]) == 0
    assert set(exported(tmp_path / "target")) == {"2024/cam.jpg"}

    assert cli.main(["migrate-layout", "--config", str(config_path), "--apply"]) == 0
    assert set(exported(tmp_path / "target")) == {"2024/Camera/cam.jpg"}


# -- review fixes: safe moves and consistent planning ------------------------------------


def _no_hardlinks(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args, **kwargs):
        raise PermissionError(errno.EPERM, "hard links not supported")

    monkeypatch.setattr(moves.os, "link", refuse)


@pytest.mark.parametrize("occupant", ["file", "dangling_symlink"])
def test_rename_fallback_never_replaces_the_destination(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occupant: str) -> None:
    _no_hardlinks(monkeypatch)
    source, destination = tmp_path / "a.jpg", tmp_path / "b" / "a.jpg"
    source.write_bytes(b"mine")
    destination.parent.mkdir()
    if occupant == "file":
        destination.write_bytes(b"theirs")
    else:
        destination.symlink_to(tmp_path / "nowhere")

    with pytest.raises(FileExistsError):
        moves.move_without_overwrite(source, destination)

    assert source.read_bytes() == b"mine"
    assert destination.is_symlink() if occupant != "file" else destination.read_bytes() == b"theirs"


def test_rename_fallback_moves_atomically_or_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_hardlinks(monkeypatch)
    source, destination = tmp_path / "a.jpg", tmp_path / "b" / "a.jpg"
    source.write_bytes(b"mine")

    moves.move_without_overwrite(source, destination)
    assert (source.exists(), destination.read_bytes()) == (False, b"mine")

    monkeypatch.setattr(moves, "_load_renameat2", lambda: None)
    with pytest.raises(moves.NoReplaceMoveUnsupported):
        moves.move_without_overwrite(destination, source)
    assert (source.exists(), destination.read_bytes()) == (False, b"mine")


def test_failed_unlink_after_link_keeps_the_journal_and_recovers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-cam", "Camera", "user-1"), [photo("cam")])
    app_config = year_only_then_album_layout(tmp_path, server)
    real_unlink = os.unlink

    def failing_unlink(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "busy", str(path))

    monkeypatch.setattr(moves.os, "unlink", failing_unlink)
    failed = migrate(tmp_path, server, app_config, apply=True)
    monkeypatch.setattr(moves.os, "unlink", real_unlink)

    assert (failed.succeeded, failed.moved) == (False, 0)
    with sqlite3.connect(tmp_path / "state.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM layout_moves").fetchone()[0] == 1

    server.requests.clear()
    retried = migrate(tmp_path, server, app_config, apply=True)

    assert (retried.succeeded, retried.resumed, retried.collisions) == (True, 1, 0)
    assert exported(tmp_path / "target") == {"2024/Camera/cam.jpg": b"cam"}
    assert tracked_paths(tmp_path) == {"cam": "2024/Camera/cam.jpg"}
    assert downloads(server) == []


def test_preview_plans_like_apply_when_a_destination_is_vacated_first(tmp_path: Path) -> None:
    # `first` moves out of 2024/Camera/photo.jpg; `second` then moves into that very path.
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-hol", "Holiday", "user-1"), [photo("first", "2024-08-01T00:00:00Z")])
    server.add_album(FakeAlbum("a-cam", "Camera", "user-1"), [photo("second", "2024-02-01T00:00:00Z")])
    app_config = album_config(tmp_path)
    app_config = replace(app_config, behavior=replace(app_config.behavior, collision_policy="skip"))
    root = tmp_path / "target"
    (root / "2024" / "Camera").mkdir(parents=True)
    (root / "2024" / "Camera" / "photo.jpg").write_bytes(b"first")
    (root / "2024" / "photo.jpg").write_bytes(b"second")
    state = StateStore(app_config.paths.state_db_path)
    state.save_asset_import(LIBRARY_SCOPE_ID, "first", "2024/Camera/photo.jpg", "imported")
    state.save_asset_import(LIBRARY_SCOPE_ID, "second", "2024/photo.jpg", "imported")
    state.close()

    preview = migrate(tmp_path, server, app_config, apply=False)
    applied = migrate(tmp_path, server, app_config, apply=True)

    assert (preview.moved, preview.collisions, preview.left_in_place) == (2, 0, 0)
    assert (applied.moved, applied.collisions, applied.left_in_place) == (2, 0, 0)
    assert exported(root) == {"2024/Holiday/photo.jpg": b"first", "2024/Camera/photo.jpg": b"second"}


def test_failed_enumeration_does_not_resume_unfinished_moves(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-cam", "Camera", "user-1"), [photo("cam")])
    app_config = year_only_then_album_layout(tmp_path, server)
    state = StateStore(app_config.paths.state_db_path)
    state.begin_move("cam", "2024/cam.jpg", "2024/Camera/cam.jpg")
    state.close()
    server.search_override = lambda body, call: httpx.Response(500)

    summary = migrate(tmp_path, server, app_config, apply=True)

    assert (summary.succeeded, summary.resumed, summary.moved) == (False, 0, 0)
    assert set(exported(tmp_path / "target")) == {"2024/cam.jpg"}
    assert tracked_paths(tmp_path) == {"cam": "2024/cam.jpg"}
