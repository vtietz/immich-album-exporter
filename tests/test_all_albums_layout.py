"""Library exports with `selection.album_folders.layout: all_albums`."""

from __future__ import annotations

from dataclasses import replace
import errno
import logging
import os
from pathlib import Path
import sqlite3

import pytest

from fake_immich_server import FakeAlbum, FakeImmichServer
from immich_album_exporter import moves
from immich_album_exporter.config import AlbumFoldersConfig, AppConfig
from immich_album_exporter.state import StateStore
from test_album_folders import ALBUM_LAYOUT, album_config, migrate, run
from test_library_export import config, downloads, exported, photo


def all_albums_config(tmp_path: Path, *, link_fallback: str = "none", **kwargs) -> AppConfig:
    folders = AlbumFoldersConfig(
        enabled=True, layout="all_albums", link_fallback=link_fallback, priority=kwargs.pop("priority", [])
    )
    return config(tmp_path, asset_folder=ALBUM_LAYOUT, album_folders=folders, **kwargs)


def same_file(root: Path, first: str, second: str) -> bool:
    return os.path.samefile(root / first, root / second)


def holiday_and_camera(server: FakeImmichServer) -> None:
    both = photo("both")
    server.add_album(FakeAlbum("a-holiday", "Holiday", "user-1"), [both])
    server.add_album(FakeAlbum("a-camera", "Camera", "user-1"), [both])
    server.add_assets([photo("loose", "2023-02-01T00:00:00Z")])


def test_asset_is_downloaded_once_and_linked_into_every_album(tmp_path: Path) -> None:
    server = FakeImmichServer()
    holiday_and_camera(server)
    app_config = all_albums_config(tmp_path, priority=["Holiday"])

    first = run(tmp_path, server, app_config)

    root = tmp_path / "target"
    assert exported(root) == {
        "2024/Camera/both.jpg": b"both",
        "2024/Holiday/both.jpg": b"both",
        "2023/No Album/loose.jpg": b"loose",
    }
    assert same_file(root, "2024/Camera/both.jpg", "2024/Holiday/both.jpg")
    assert sorted(downloads(server)) == ["both", "loose"]
    assert (first.assets_imported, first.links_created, first.links_failed) == (2, 1, 0)

    server.requests.clear()
    second = run(tmp_path, server, app_config)
    assert downloads(server) == []
    assert (second.assets_imported, second.links_created, second.assets_skipped) == (0, 0, 3)


def test_missing_path_is_recreated_from_a_surviving_copy(tmp_path: Path) -> None:
    server = FakeImmichServer()
    holiday_and_camera(server)
    app_config = all_albums_config(tmp_path)
    run(tmp_path, server, app_config)
    root = tmp_path / "target"

    (root / "2024/Holiday/both.jpg").unlink()
    server.requests.clear()
    summary = run(tmp_path, server, app_config)

    assert downloads(server) == []
    assert summary.links_created == 1
    assert same_file(root, "2024/Camera/both.jpg", "2024/Holiday/both.jpg")

    # With every copy gone, the asset is downloaded once more and linked again.
    (root / "2024/Holiday/both.jpg").unlink()
    (root / "2024/Camera/both.jpg").unlink()
    run(tmp_path, server, app_config)
    assert downloads(server) == ["both"]
    assert same_file(root, "2024/Camera/both.jpg", "2024/Holiday/both.jpg")


def test_membership_changes_keep_existing_paths(tmp_path: Path) -> None:
    server = FakeImmichServer()
    asset = photo("p")
    server.add_album(FakeAlbum("a-old", "Old", "user-1"), [asset])
    app_config = all_albums_config(tmp_path)
    run(tmp_path, server, app_config)

    server.albums.pop("a-old")
    server.add_album(FakeAlbum("a-new", "New", "user-1"), [asset])
    server.requests.clear()
    summary = run(tmp_path, server, app_config)

    root = tmp_path / "target"
    assert set(exported(root)) == {"2024/Old/p.jpg", "2024/New/p.jpg"}
    assert same_file(root, "2024/Old/p.jpg", "2024/New/p.jpg")
    assert (downloads(server), summary.links_created) == ([], 1)


def test_switch_from_single_folder_layout_reuses_the_existing_file(tmp_path: Path) -> None:
    server = FakeImmichServer()
    holiday_and_camera(server)
    run(tmp_path, server, album_config(tmp_path, priority=["Camera"]))
    root = tmp_path / "target"
    assert set(exported(root)) == {"2024/Camera/both.jpg", "2023/No Album/loose.jpg"}

    server.requests.clear()
    summary = run(tmp_path, server, all_albums_config(tmp_path))

    assert downloads(server) == []
    assert set(exported(root)) == {"2024/Camera/both.jpg", "2024/Holiday/both.jpg", "2023/No Album/loose.jpg"}
    assert same_file(root, "2024/Camera/both.jpg", "2024/Holiday/both.jpg")
    assert (summary.links_created, summary.assets_imported) == (1, 0)


def test_albums_with_the_same_folder_name_share_one_file(tmp_path: Path) -> None:
    server = FakeImmichServer()
    asset = photo("p")
    server.add_album(FakeAlbum("a-1", "Trip", "user-1"), [asset])
    server.add_album(FakeAlbum("a-2", "trip:", "user-1"), [asset])
    server.add_album(FakeAlbum("a-3", "Trip", "user-1"), [asset])

    summary = run(tmp_path, server, all_albums_config(tmp_path))

    assert set(exported(tmp_path / "target")) == {"2024/Trip/p.jpg", "2024/trip/p.jpg"}
    assert (summary.assets_imported, summary.links_created) == (1, 1)


def test_links_never_overwrite_an_existing_file(tmp_path: Path) -> None:
    server = FakeImmichServer()
    holiday_and_camera(server)
    root = tmp_path / "target"
    (root / "2024/Holiday").mkdir(parents=True)
    (root / "2024/Holiday/both.jpg").write_bytes(b"someone else's file")

    run(tmp_path, server, all_albums_config(tmp_path, priority=["Camera"]))

    assert (root / "2024/Holiday/both.jpg").read_bytes() == b"someone else's file"
    assert same_file(root, "2024/Camera/both.jpg", "2024/Holiday/both_01.jpg")


def _no_hardlinks(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args, **kwargs):
        raise PermissionError(errno.EPERM, "hard links not supported")

    monkeypatch.setattr(moves.os, "link", refuse)


def test_missing_hardlink_support_is_reported_without_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server = FakeImmichServer()
    holiday_and_camera(server)
    _no_hardlinks(monkeypatch)

    with caplog.at_level(logging.WARNING):
        summary = run(tmp_path, server, all_albums_config(tmp_path, priority=["Camera"]))

    assert set(exported(tmp_path / "target")) == {"2024/Camera/both.jpg", "2023/No Album/loose.jpg"}
    assert summary.links_failed == 1
    assert "link_fallback: copy" in caplog.text
    assert "failed_links=1" in caplog.text

    # Once links work, the entry is created at the reserved path.
    monkeypatch.undo()
    server.requests.clear()
    second = run(tmp_path, server, all_albums_config(tmp_path, priority=["Camera"]))
    assert (downloads(server), second.links_created) == ([], 1)
    assert same_file(tmp_path / "target", "2024/Camera/both.jpg", "2024/Holiday/both.jpg")


def test_link_fallback_copy_stores_a_separate_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeImmichServer()
    holiday_and_camera(server)
    _no_hardlinks(monkeypatch)

    summary = run(tmp_path, server, all_albums_config(tmp_path, link_fallback="copy"))

    root = tmp_path / "target"
    assert exported(root)["2024/Holiday/both.jpg"] == b"both"
    assert not same_file(root, "2024/Camera/both.jpg", "2024/Holiday/both.jpg")
    assert (summary.copies_created, summary.links_failed, downloads(server).count("both")) == (1, 0, 1)
    assert (root / "2024/Holiday/both.jpg").stat().st_mtime == (root / "2024/Camera/both.jpg").stat().st_mtime


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    server = FakeImmichServer()
    holiday_and_camera(server)
    app_config = all_albums_config(tmp_path)
    app_config = replace(app_config, behavior=replace(app_config.behavior, dry_run=True))

    summary = run(tmp_path, server, app_config)

    assert exported(tmp_path / "target") == {}
    assert downloads(server) == []
    assert (summary.assets_imported, summary.links_created) == (2, 1)


def test_migrate_layout_skips_all_albums_profiles(tmp_path: Path) -> None:
    server = FakeImmichServer()
    holiday_and_camera(server)

    summary = migrate(tmp_path, server, all_albums_config(tmp_path), apply=True)

    assert summary.skipped_profile


def test_filename_template_error_skips_only_that_asset(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-1", "Trip", "user-1"), [photo("bad"), photo("good")])
    app_config = all_albums_config(tmp_path)
    app_config.templates.filename = (
        "{{ original_stem }}{{ '' if original_stem != 'bad' else asset.missing }}{{ collision_suffix }}{{ ext }}"
    )

    summary = run(tmp_path, server, app_config)

    assert summary.succeeded
    assert set(exported(tmp_path / "target")) == {"2024/Trip/good.jpg"}


def test_entry_placed_before_an_interruption_is_adopted_not_duplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeImmichServer()
    holiday_and_camera(server)
    app_config = all_albums_config(tmp_path, priority=["Camera"])
    real_save = StateStore.save_asset_import

    def crash_after_linking(self, album_id, asset_id, target_relpath, status):
        if album_id.endswith("a-holiday") and status == "imported":
            raise KeyboardInterrupt("process stopped")
        return real_save(self, album_id, asset_id, target_relpath, status)

    monkeypatch.setattr(StateStore, "save_asset_import", crash_after_linking)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, server, app_config)
    monkeypatch.undo()

    server.requests.clear()
    summary = run(tmp_path, server, app_config)

    root = tmp_path / "target"
    assert set(exported(root)) == {"2024/Camera/both.jpg", "2024/Holiday/both.jpg", "2023/No Album/loose.jpg"}
    assert same_file(root, "2024/Camera/both.jpg", "2024/Holiday/both.jpg")
    # "loose" comes after the interruption and was never exported; "both" is not downloaded again.
    assert (downloads(server), summary.links_created) == (["loose"], 0)
    with sqlite3.connect(tmp_path / "state.db") as connection:
        statuses = {row[0] for row in connection.execute("SELECT status FROM asset_imports")}
    assert statuses == {"imported"}


def test_a_later_copy_is_used_when_the_first_cannot_be_linked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeImmichServer()
    asset = photo("p")
    for album_id, name in [("a-1", "A"), ("a-2", "B"), ("a-3", "C")]:
        server.add_album(FakeAlbum(album_id, name, "user-1"), [asset])
    real_link = os.link

    def cross_device(source, destination, *args, **kwargs):
        if str(source).endswith("A/p.jpg") and str(destination).endswith("C/p.jpg"):
            raise OSError(errno.EXDEV, "cross-device link")
        return real_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(moves.os, "link", cross_device)
    summary = run(tmp_path, server, all_albums_config(tmp_path))

    root = tmp_path / "target"
    assert (summary.links_created, summary.links_failed, summary.copies_created) == (2, 0, 0)
    assert same_file(root, "2024/A/p.jpg", "2024/C/p.jpg")


def test_downloads_never_replace_a_dangling_symlink(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-1", "Trip", "user-1"), [photo("p")])
    folder = tmp_path / "target/2024/Trip"
    folder.mkdir(parents=True)
    (folder / "p.jpg").symlink_to(tmp_path / "nowhere")

    run(tmp_path, server, all_albums_config(tmp_path))

    assert (folder / "p.jpg").is_symlink()
    assert (folder / "p_01.jpg").read_bytes() == b"p"


def test_placement_without_hardlinks_or_renameat2_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_hardlinks(monkeypatch)
    monkeypatch.setattr(moves, "_load_renameat2", lambda: None)
    temporary = tmp_path / "file.part"
    temporary.write_bytes(b"new")
    os.utime(temporary, (1_000_000, 1_000_000))

    moves.place_without_overwrite(temporary, tmp_path / "out/file.jpg")
    assert (tmp_path / "out/file.jpg").read_bytes() == b"new"
    assert (tmp_path / "out/file.jpg").stat().st_mtime == 1_000_000
    assert not temporary.exists()

    temporary.write_bytes(b"other")
    with pytest.raises(FileExistsError):
        moves.place_without_overwrite(temporary, tmp_path / "out/file.jpg")
    assert (tmp_path / "out/file.jpg").read_bytes() == b"new"
