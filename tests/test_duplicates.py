"""Identical originals under different asset IDs (`behavior.deduplicate_identical_assets`)."""

from __future__ import annotations

import base64
import csv
from dataclasses import replace
import hashlib
import io
from pathlib import Path

from fake_immich_server import FakeAlbum, FakeAsset, FakeImmichServer
from immich_album_exporter.config import AlbumFoldersConfig, AppConfig
from immich_album_exporter.duplicates import content_checksum, find_duplicate_groups, normalize_sha1
from immich_album_exporter.duplicates_report import duplicates_report
from immich_album_exporter.exporter import AlbumExporter
from immich_album_exporter.immich_client import ImmichClient
from immich_album_exporter.template import TemplateRenderer
from immich_album_exporter.state import StateStore
from test_album_folders import ALBUM_LAYOUT, build, run
from test_library_export import config, downloads, exported


def sha1_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha1(data).digest()).decode()


def upload(asset_id: str, content: bytes, *, name: str = "IMG_1234.jpg", owner: str = "user-1", **kwargs) -> FakeAsset:
    """An uploaded asset: Immich reports the SHA-1 of its content."""
    return FakeAsset(
        id=asset_id,
        original_file_name=name,
        file_created_at="2024-06-01T12:00:00Z",
        content=content,
        owner_id=owner,
        checksum=sha1_b64(content),
        file_size=len(content),
        created_at="2024-06-02T00:00:00Z",
        **kwargs,
    )


def library_copy(asset_id: str, content: bytes, *, name: str = "IMG_1234.jpg", owner: str = "user-1") -> FakeAsset:
    """An external-library asset with a path-based checksum."""
    return FakeAsset(
        id=asset_id,
        original_file_name=name,
        file_created_at="2024-06-01T12:00:00Z",
        content=content,
        owner_id=owner,
        checksum=sha1_b64(f"/family/{asset_id}".encode()),
        checksum_algorithm="sha1-path",
        library_id="family-library",
        file_size=len(content),
        created_at="2024-01-01T00:00:00Z",
    )


def folders_config(tmp_path: Path, *, layout: str = "all_albums", include_shared: bool = False, **kwargs) -> AppConfig:
    folders = AlbumFoldersConfig(enabled=True, layout=layout, include_shared=include_shared)
    return config(tmp_path, asset_folder=ALBUM_LAYOUT, album_folders=folders, **kwargs)


def without_dedup(app_config: AppConfig) -> AppConfig:
    return replace(app_config, behavior=replace(app_config.behavior, deduplicate_identical_assets=False))


def report(tmp_path: Path, server: FakeImmichServer, app_config: AppConfig) -> list[dict[str, str]]:
    exporter, state, client = build(tmp_path, server, app_config)
    output = io.StringIO()
    try:
        duplicates_report(exporter, state, output)
    finally:
        state.close()
        client.close()
    fields = ["user", "group_sha1", "asset_id", "preferred", "owner", "source", "checksum", "original_file_name", "file", "action"]
    return list(csv.DictReader(io.StringIO(output.getvalue()), fieldnames=fields))


def test_identical_assets_in_one_album_get_one_entry_without_suffix_copy(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(
        FakeAlbum("a-holiday", "Holiday", "user-1"),
        [upload("up", b"same bytes"), library_copy("lib", b"same bytes")],
    )

    summary = run(tmp_path, server, folders_config(tmp_path))

    assert exported(tmp_path / "target") == {"2024/Holiday/IMG_1234.jpg": b"same bytes"}
    # The library copy is hashed (path checksum), the preferred upload downloaded.
    assert sorted(downloads(server)) == ["lib", "up"]
    assert (summary.assets_imported, summary.duplicates_merged) == (1, 1)

    server.requests.clear()
    again = run(tmp_path, server, folders_config(tmp_path))
    assert downloads(server) == []  # the hash is cached
    assert exported(tmp_path / "target") == {"2024/Holiday/IMG_1234.jpg": b"same bytes"}
    assert again.assets_imported == 0


def test_album_memberships_of_identical_assets_are_merged_and_linked(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(FakeAlbum("a-holiday", "Holiday", "user-1"), [upload("up", b"photo")])
    server.add_album(FakeAlbum("a-family", "Family", "user-1"), [library_copy("lib", b"photo")])

    run(tmp_path, server, folders_config(tmp_path))

    root = tmp_path / "target"
    assert set(exported(root)) == {"2024/Family/IMG_1234.jpg", "2024/Holiday/IMG_1234.jpg"}
    assert (root / "2024/Family/IMG_1234.jpg").samefile(root / "2024/Holiday/IMG_1234.jpg")
    assert downloads(server).count("up") == 1


def test_single_folder_layout_exports_once_using_merged_albums(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_assets([upload("up", b"photo")])  # in no album itself
    server.add_album(FakeAlbum("a-family", "Family", "user-1"), [library_copy("lib", b"photo")])

    summary = run(tmp_path, server, folders_config(tmp_path, layout="single"))

    assert exported(tmp_path / "target") == {"2024/Family/IMG_1234.jpg": b"photo"}
    assert (summary.assets_imported, summary.duplicates_merged) == (1, 1)


def test_library_copy_is_exported_when_the_upload_cannot_be_served(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(
        FakeAlbum("a-holiday", "Holiday", "user-1"),
        [upload("up", b"photo"), library_copy("lib", b"photo")],
    )
    server.failing_downloads.add("up")

    summary = run(tmp_path, server, folders_config(tmp_path))

    assert exported(tmp_path / "target") == {"2024/Holiday/IMG_1234.jpg": b"photo"}
    assert (summary.assets_imported, summary.assets_failed) == (1, 0)


def test_identical_copy_of_another_user_adds_its_shared_album(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_assets([upload("mine", b"photo")])
    server.add_album(
        FakeAlbum("a-family", "Family", "family", member_ids=["user-1"]),
        [upload("theirs", b"photo", owner="family")],
    )

    run(tmp_path, server, folders_config(tmp_path, include_shared=True))

    # Own asset, placed in the shared album of its identical copy; only it is downloaded.
    assert exported(tmp_path / "target") == {"2024/Family/IMG_1234.jpg": b"photo"}
    assert downloads(server) == ["mine"]


def test_same_name_and_size_with_different_bytes_are_not_merged(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(
        FakeAlbum("a-holiday", "Holiday", "user-1"),
        [upload("up", b"photo-A"), library_copy("lib", b"photo-B")],
    )

    summary = run(tmp_path, server, folders_config(tmp_path))

    assert sorted(exported(tmp_path / "target").values()) == [b"photo-A", b"photo-B"]
    assert summary.duplicates_merged == 0


def test_existing_suffix_copies_are_left_alone_and_reported(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(
        FakeAlbum("a-holiday", "Holiday", "user-1"),
        [upload("up", b"photo"), library_copy("lib", b"photo")],
    )
    app_config = folders_config(tmp_path)
    run(tmp_path, server, without_dedup(app_config))
    root = tmp_path / "target"
    before = exported(root)
    assert set(before) == {"2024/Holiday/IMG_1234.jpg", "2024/Holiday/IMG_1234_01.jpg"}

    summary = run(tmp_path, server, app_config)
    assert exported(root) == before
    assert summary.assets_imported == summary.links_created == 0

    rows = report(tmp_path, server, app_config)
    by_asset = {row["asset_id"]: row for row in rows}
    assert by_asset["up"]["preferred"] == "yes"
    assert by_asset["up"]["action"] == "keep"
    assert by_asset["lib"]["action"] == "remove_copy"
    assert by_asset["lib"]["checksum"] == "hashed"
    assert by_asset["lib"]["source"] == "external_library"

    # After removing the reported copy locally, sync does not recreate it.
    (root / by_asset["lib"]["file"]).unlink()
    server.requests.clear()
    run(tmp_path, server, app_config)
    assert set(exported(root)) == {by_asset["up"]["file"]}
    assert downloads(server) == []


def test_content_checksum_trusts_only_content_based_checksums() -> None:
    digest = sha1_b64(b"x")
    assert content_checksum({"checksum": digest}) == hashlib.sha1(b"x").hexdigest()
    assert content_checksum({"checksum": digest, "checksumAlgorithm": "sha1"}) is not None
    assert content_checksum({"checksum": digest, "checksumAlgorithm": "sha1-path"}) is None
    # A library asset without an algorithm may carry a path checksum.
    assert content_checksum({"checksum": digest, "libraryId": "lib"}) is None
    assert content_checksum({"checksum": digest, "libraryId": "lib", "checksumAlgorithm": "sha1"}) is not None
    assert normalize_sha1(hashlib.sha1(b"x").hexdigest().upper()) == hashlib.sha1(b"x").hexdigest()
    assert normalize_sha1("not a checksum") is None


def test_unique_sizes_are_never_hashed_and_groups_need_an_own_asset() -> None:
    hashed: list[str] = []

    def hash_bytes(asset: dict) -> str:
        hashed.append(asset["id"])
        return "h"

    def path_asset(asset_id: str, size: int, owner: str = "me") -> dict:
        return {"id": asset_id, "ownerId": owner, "checksum": "x", "checksumAlgorithm": "sha1-path",
                "exifInfo": {"fileSizeInByte": size}}

    groups = find_duplicate_groups([path_asset("a", 1), path_asset("b", 2)], "me", hash_bytes)
    assert groups == [] and hashed == []

    groups = find_duplicate_groups([path_asset("a", 1, "other"), path_asset("b", 1, "other")], "me", hash_bytes)
    assert groups == []

    groups = find_duplicate_groups([path_asset("b", 1), path_asset("a", 1)], "me", hash_bytes)
    assert [group.ids for group in groups] == [["a", "b"]]


def test_cli_rejects_report_options_for_other_commands(tmp_path: Path) -> None:
    import pytest
    from immich_album_exporter import __main__ as cli

    with pytest.raises(SystemExit):
        cli.main(["sync-once", "--output", str(tmp_path / "x.csv")])
    with pytest.raises(SystemExit):
        cli.main(["duplicates-report", "--apply"])


def test_changed_external_original_is_hashed_again_not_taken_from_an_old_export(tmp_path: Path) -> None:
    server = FakeImmichServer()
    lib = library_copy("lib", b"photo")
    lib.file_modified_at = "2024-01-01T00:00:00Z"
    server.add_album(FakeAlbum("a-holiday", "Holiday", "user-1"), [upload("up", b"photo"), lib])
    app_config = folders_config(tmp_path)
    run(tmp_path, server, without_dedup(app_config))  # exports the old bytes of "lib" as _01
    run(tmp_path, server, app_config)  # caches the hash of the old bytes

    # The external file changes (same size); Immich reports a new modification time.
    lib.content = b"phot2"
    lib.file_modified_at = "2024-02-01T00:00:00Z"
    server.requests.clear()
    summary = run(tmp_path, server, app_config)

    assert summary.duplicates_merged == 0
    assert "lib" in downloads(server)


def test_report_never_suggests_removing_a_locally_modified_file(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(
        FakeAlbum("a-holiday", "Holiday", "user-1"),
        [upload("up", b"photo"), library_copy("lib", b"photo")],
    )
    app_config = folders_config(tmp_path)
    run(tmp_path, server, without_dedup(app_config))
    root = tmp_path / "target"
    (root / "2024/Holiday/IMG_1234_01.jpg").write_bytes(b"edited")

    rows = {row["asset_id"]: row for row in report(tmp_path, server, app_config)}

    assert rows["lib"]["action"] == "modified"
    assert rows["up"]["action"] == "keep"


def test_report_does_not_write_to_the_state_database(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_album(
        FakeAlbum("a-holiday", "Holiday", "user-1"),
        [upload("up", b"photo"), library_copy("lib", b"photo")],
    )
    app_config = folders_config(tmp_path)
    run(tmp_path, server, without_dedup(app_config))
    database = app_config.paths.state_db_path
    before = database.read_bytes()

    client = ImmichClient("http://immich/api", api_key="secret", transport=server.transport())
    state = StateStore(database, read_only=True)
    renderer = TemplateRenderer(
        app_config.templates.folder, app_config.templates.filename, asset_folder_template=app_config.templates.asset_folder
    )
    try:
        result = duplicates_report(AlbumExporter(app_config, client, state, renderer), state, io.StringIO())
    finally:
        state.close()
        client.close()

    assert result.groups == 1
    assert database.read_bytes() == before


def test_other_users_copies_are_ignored_without_include_shared(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_assets([upload("mine", b"photo")])
    # An album the user owns, holding another user's identical copy.
    server.add_album(FakeAlbum("a-own", "Own", "user-1"), [upload("theirs", b"photo", owner="family")])

    summary = run(tmp_path, server, folders_config(tmp_path, include_shared=False))

    assert exported(tmp_path / "target") == {"2024/No Album/IMG_1234.jpg": b"photo"}
    assert summary.duplicates_merged == 0
