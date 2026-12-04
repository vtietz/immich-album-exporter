from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from fnmatch import fnmatch
import logging
import os
from pathlib import Path
import shutil
import tempfile
import time
from typing import Any

from croniter import croniter
import httpx

from .album_folders import EligibleAlbum, choose_album, lookup_album_memberships, ordered_albums
from .config import AppConfig, PollConfig
from .duplicates import DuplicateGroup, find_duplicate_groups, fingerprint
from .immich_client import (
    AlbumIdentityError,
    EnumerationError,
    ImmichClient,
    LibraryEnumerationError,
    album_member_ids,
    album_owner_id,
)
from .metadata import parse_datetime, resolve_album_date, resolve_asset_date, resolve_extension, resolve_original_filename
from .moves import HardLinkUnsupported, link_without_overwrite, place_without_overwrite, resume_pending_moves
from .state import AssetImportRecord, StateStore
from .template import TemplateRenderError, TemplateRenderer


logger = logging.getLogger(__name__)

# State scope (`asset_imports.album_id`) of assets exported with `selection.source: library`.
# Album IDs are UUIDs, so this can never collide with a real album.
LIBRARY_SCOPE_ID = "__library__"
# State scopes of the entries of `selection.album_folders.layout: all_albums`: one per
# eligible album, and one for the fallback folder of assets in no eligible album.
ALL_ALBUMS_SCOPE_PREFIX = f"{LIBRARY_SCOPE_ID}:album:"
ALL_ALBUMS_FALLBACK_SCOPE_ID = f"{LIBRARY_SCOPE_ID}:fallback"

ALBUM_PERMISSIONS = "album.read, asset.read, asset.download"
LIBRARY_PERMISSIONS = "user.read, asset.read, asset.download"
ALBUM_FOLDER_PERMISSIONS = "user.read, album.read, asset.read, asset.download"


@dataclass(slots=True)
class LibrarySnapshot:
    """A complete, successful enumeration of one account's library."""

    account_id: str
    assets: list[dict[str, Any]]
    # Eligible albums per asset ID; None unless selection.album_folders is enabled.
    memberships: dict[str, list[EligibleAlbum]] | None = None
    # Every asset of an eligible album by ID, including other users' assets.
    album_assets: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(slots=True)
class SyncSummary:
    albums_seen: int = 0
    assets_imported: int = 0
    assets_skipped: int = 0
    assets_conflicted: int = 0
    albums_failed: int = 0
    # Downloads that failed; they are retried on the next run.
    assets_failed: int = 0
    # Library mode only.
    library_failed: int = 0
    assets_not_owned: int = 0
    assets_unverified: int = 0
    # layout: all_albums only. Album entries created from an already exported file.
    links_created: int = 0
    copies_created: int = 0
    # Entries not created because the filesystem cannot hard link (and link_fallback is none).
    links_failed: int = 0
    # Library mode only. Own assets not exported separately because an identical one is.
    duplicates_merged: int = 0

    @property
    def succeeded(self) -> bool:
        return self.albums_failed == 0 and self.library_failed == 0


class _ProfileLogger(logging.LoggerAdapter):
    """Prefixes log lines with the user name in multi-user mode."""

    def __init__(self, base: logging.Logger, name: str | None) -> None:
        super().__init__(base, {})
        self._prefix = f"[{name}] " if name else ""

    def process(self, msg: Any, kwargs: Any) -> tuple[Any, Any]:
        return f"{self._prefix}{msg}", kwargs


def poll_delay_seconds(poll: PollConfig, now: datetime | None = None) -> float:
    if poll.cron is not None:
        reference = now or datetime.now().astimezone()
        next_run = croniter(poll.cron, reference).get_next(datetime)
        return max((next_run - reference).total_seconds(), 0.0)

    if poll.interval_seconds is None:
        raise ValueError("poll.interval_seconds is required when poll.cron is not configured")

    return float(poll.interval_seconds)


class AlbumExporter:
    def __init__(self, config: AppConfig, client: ImmichClient, state: StateStore, renderer: TemplateRenderer) -> None:
        self._config = config
        self._client = client
        self._state = state
        self._renderer = renderer
        self._log = _ProfileLogger(logger, config.name)
        self._link_failure_reported = False

    @property
    def name(self) -> str | None:
        return self._config.name

    @property
    def _is_library(self) -> bool:
        return self._config.selection.source == "library"

    @property
    def _is_all_albums(self) -> bool:
        album_folders = self._config.selection.album_folders
        return self._is_library and album_folders.enabled and album_folders.layout == "all_albums"

    @property
    def config(self) -> AppConfig:
        return self._config

    @property
    def log(self) -> logging.LoggerAdapter:
        return self._log

    def run_once(self) -> SyncSummary:
        if not self._config.behavior.dry_run:
            # Finish moves of an interrupted layout migration first, so their files
            # are found at their new paths instead of being downloaded again.
            resume_pending_moves(self._state, self._config.paths.target_root, LIBRARY_SCOPE_ID, self._log)
        if self._is_library:
            return self._run_library_once()
        return self._run_albums_once()

    def enumerate_library(self) -> LibrarySnapshot | None:
        """Enumerate the library (and album memberships, if enabled) completely, or log why not."""
        try:
            account_id = self._client.get_my_user_id()
            expected_id = self._config.selection.user_id
            if expected_id and expected_id != account_id:
                # Guards against a profile configured with someone else's API key.
                raise LibraryEnumerationError(
                    f"the credentials belong to user {account_id}, but selection.user_id is {expected_id}"
                )
            # Enumerate completely before downloading, like album exports.
            assets = self._client.get_library_assets()
        except (EnumerationError, httpx.HTTPError) as error:
            self._log.error("Failed to enumerate the library: %s", _describe_error(error, LIBRARY_PERMISSIONS))
            return None

        snapshot = LibrarySnapshot(account_id=account_id, assets=assets)
        album_folders = self._config.selection.album_folders
        if album_folders.enabled:
            try:
                snapshot.memberships = lookup_album_memberships(
                    self._client,
                    account_id,
                    album_folders,
                    self._config.behavior.ignored_album_patterns,
                    album_assets=snapshot.album_assets,
                )
            except (EnumerationError, httpx.HTTPError) as error:
                # Without complete memberships no asset may be placed: any of them
                # could be in the album that failed, so none goes to the fallback folder.
                self._log.error(
                    "Failed to look up album memberships; nothing is exported in this run: %s",
                    _describe_error(error, ALBUM_FOLDER_PERMISSIONS),
                )
                return None
        return snapshot

    def owned_assets(self, snapshot: LibrarySnapshot, summary: SyncSummary | None = None) -> list[dict[str, Any]]:
        owned: list[dict[str, Any]] = []
        for asset in snapshot.assets:
            owner_id = asset.get("ownerId")
            if not isinstance(owner_id, str) or not owner_id:
                if summary is not None:
                    summary.assets_unverified += 1
                self._log.warning("Skipping asset %s because Immich did not report its owner", asset["id"])
                continue
            if owner_id != snapshot.account_id:
                # Partner assets appear in search results but belong to another account.
                if summary is not None:
                    summary.assets_not_owned += 1
                self._log.debug("Skipping asset %s owned by user %s", asset["id"], owner_id)
                continue
            owned.append(asset)
        return owned

    def album_folder(self, snapshot: LibrarySnapshot, asset_id: str, aliases: list[str] | None = None) -> str | None:
        """Folder of an asset; with `aliases` (identical assets), their albums count as well."""
        if snapshot.memberships is None:
            return None
        settings = self._config.selection.album_folders
        albums = _merged_albums(snapshot, [asset_id, *(aliases or [])])
        return choose_album(albums, settings.priority).name if albums else settings.fallback

    def find_duplicates(
        self, snapshot: LibrarySnapshot, owned: list[dict[str, Any]], *, force: bool = False, read_only: bool = False
    ) -> list[DuplicateGroup]:
        """Groups of identical originals among `owned` and, with `include_shared`, other users' copies in eligible albums.

        `read_only` computes missing hashes without caching them.
        """
        if not force and not self._config.behavior.deduplicate_identical_assets:
            return []
        owned_ids = {asset["id"] for asset in owned}
        candidates = [asset for asset in owned if not self._is_deleted_or_trashed_asset(asset)]
        # Other users' assets may sit in owned albums too; they only count with include_shared.
        foreign = snapshot.album_assets.values() if self._config.selection.album_folders.include_shared else []
        for asset in foreign:
            owner_id = asset.get("ownerId")
            if asset["id"] in owned_ids or not isinstance(owner_id, str) or owner_id == snapshot.account_id:
                continue
            if not self._is_deleted_or_trashed_asset(asset):
                candidates.append(asset)
        persist = not read_only and not self._config.behavior.dry_run
        return find_duplicate_groups(
            candidates, snapshot.account_id, lambda asset: self._hash_bytes(asset, persist=persist)
        )

    def _hash_bytes(self, asset: dict[str, Any], *, persist: bool) -> str | None:
        """SHA-1 of an asset's current original bytes: cached for its current fingerprint, or streamed.

        Exported files are not used: they may hold an older version of a changed original.
        """
        asset_id = asset["id"]
        key = fingerprint(asset)
        cached = self._state.get_content_hash(asset_id, key)
        if cached is not None:
            return cached
        try:
            digest = self._client.hash_asset_original(asset_id)
        except httpx.HTTPError as error:
            self._log.warning("Cannot compare asset %s with identical candidates: %s", asset_id, _describe_error(error))
            return None
        if persist:
            self._state.save_content_hash(asset_id, key, digest)
        return digest

    def render_library_folder(self, asset: dict[str, Any], album_folder: str | None) -> str:
        """Relative folder a library asset is exported to under the current templates."""
        return self._renderer.render_asset_folder(
            asset=asset, asset_date=resolve_asset_date(asset), album_folder=album_folder
        )

    def _run_library_once(self) -> SyncSummary:
        summary = SyncSummary()
        snapshot = self.enumerate_library()
        if snapshot is None:
            summary.library_failed += 1
            self._log_summary(summary)
            return summary

        pending = {move.asset_id for move in self._state.pending_moves()}
        self._link_failure_reported = False
        owned = self.owned_assets(snapshot, summary)
        group_of = {asset_id: group for group in self.find_duplicates(snapshot, owned) for asset_id in group.ids}
        handled: set[str] = set()
        for asset in owned:
            group = group_of.get(asset["id"])
            if group is not None:
                if asset["id"] in handled:
                    summary.duplicates_merged += 1
                    continue
                handled.update(group.ids)
                # Export the preferred copy (an own asset); the others are identical.
                asset = group.members[0]
                self._log.debug(
                    "Asset %s has identical copies %s; exporting it once", asset["id"], ", ".join(group.ids[1:])
                )
            ids = group.ids if group is not None else [asset["id"]]
            if pending.intersection(ids):
                self._log.warning("Skipping asset %s because a layout move for it is unfinished", asset["id"])
                summary.assets_failed += 1
                continue
            if self._is_all_albums:
                self._export_to_all_albums(snapshot, asset, summary, aliases=ids[1:])
                continue
            result = self._import_asset(
                LIBRARY_SCOPE_ID,
                None,
                asset,
                None,
                album_folder=self.album_folder(snapshot, asset["id"], ids[1:]),
                aliases=ids[1:],
            )
            self._count(summary, result)

        self._log_summary(summary)
        return summary

    def _run_albums_once(self) -> SyncSummary:
        summary = SyncSummary()
        candidate_albums = self._client.list_albums(self._config.selection.mode)

        for album_stub in candidate_albums:
            album_id = album_stub["id"]

            if self._config.selection.include_album_ids and album_id not in self._config.selection.include_album_ids:
                continue
            if album_id in self._config.selection.exclude_album_ids:
                continue

            try:
                album = self._client.get_album(album_id)
                if self._matches_ignored_album_patterns(album):
                    continue
                if not self._matches_user_filter(album):
                    continue
                if not self._matches_start_date_filter(album):
                    continue

                # Enumerate completely before touching state or the target, so a
                # failed or partial enumeration never looks like an empty album.
                assets = self._client.get_album_assets(album)
            except (EnumerationError, httpx.HTTPError) as error:
                summary.albums_failed += 1
                self._log.error("Failed to enumerate album %s: %s", album_id, _describe_error(error, ALBUM_PERMISSIONS))
                continue

            summary.albums_seen += 1
            album_directory = None
            if self._config.templates.asset_folder is None:
                album_directory = self._resolve_album_directory(album)

            for asset in assets:
                self._count(summary, self._import_asset(album_id, album, asset, album_directory))

        self._log_summary(summary)
        return summary

    @staticmethod
    def _count(summary: SyncSummary, result: str) -> None:
        if result == "imported":
            summary.assets_imported += 1
        elif result == "conflict":
            summary.assets_conflicted += 1
        elif result == "failed":
            summary.assets_failed += 1
        else:
            summary.assets_skipped += 1

    def _log_summary(self, summary: SyncSummary) -> None:
        status = "finished" if summary.succeeded else "finished with errors"
        if not summary.succeeded:
            log = self._log.error
        elif summary.assets_failed or summary.assets_unverified or summary.links_failed:
            log = self._log.warning
        else:
            log = self._log.info
        if self._is_library:
            links = f" duplicates_merged={summary.duplicates_merged}" if summary.duplicates_merged else ""
            if self._is_all_albums:
                links += (
                    f" linked={summary.links_created} copied={summary.copies_created}"
                    f" failed_links={summary.links_failed}"
                )
            log(
                "Sync %s: source=library imported=%s skipped=%s conflicted=%s failed_downloads=%s "
                "not_owned=%s unverified_owner=%s failed_enumeration=%s%s",
                status,
                summary.assets_imported,
                summary.assets_skipped,
                summary.assets_conflicted,
                summary.assets_failed,
                summary.assets_not_owned,
                summary.assets_unverified,
                summary.library_failed,
                links,
            )
            return
        log(
            "Sync %s: albums=%s imported=%s skipped=%s conflicted=%s failed_downloads=%s failed_albums=%s",
            status,
            summary.albums_seen,
            summary.assets_imported,
            summary.assets_skipped,
            summary.assets_conflicted,
            summary.assets_failed,
            summary.albums_failed,
        )

    def run_forever(self) -> None:
        while True:
            self.run_once()
            sleep_seconds = self._poll_delay_seconds()
            self._log.info("Next sync in %.1f seconds", sleep_seconds)
            time.sleep(sleep_seconds)

    def _poll_delay_seconds(self, now: datetime | None = None) -> float:
        return poll_delay_seconds(self._config.poll, now)

    def _matches_user_filter(self, album: dict[str, Any]) -> bool:
        user_id = self._config.selection.user_id
        if not user_id:
            return True

        mode = self._config.selection.mode
        owner_id = album_owner_id(album)
        if owner_id is None:
            # Never widen the selection when the owner cannot be established.
            raise AlbumIdentityError(
                f"Album {album.get('id')} has no recognizable owner; cannot apply selection.user_id"
            )
        member_ids = album_member_ids(album)

        if mode == "owned":
            return owner_id == user_id
        if mode == "shared":
            return user_id in member_ids and owner_id != user_id
        return owner_id == user_id or user_id in member_ids

    def _matches_start_date_filter(self, album: dict[str, Any]) -> bool:
        selection_start_date = self._config.selection.start_date
        if selection_start_date is None:
            return True

        album_created_at = parse_datetime(album.get("createdAt"))
        if album_created_at is None:
            self._log.info(
                "Skipping album %s because createdAt is missing and selection.start_date is configured",
                album.get("id"),
            )
            return False

        return album_created_at >= selection_start_date

    def _matches_ignored_album_patterns(self, album: dict[str, Any]) -> bool:
        patterns = self._config.behavior.ignored_album_patterns
        if not patterns:
            return False

        album_id = album.get("id")
        album_name = str(album.get("albumName") or album.get("name") or album_id or "")
        for pattern in patterns:
            if fnmatch(album_name, pattern):
                self._log.info("Skipping album %s (%s) due to ignored pattern %r", album_id, album_name, pattern)
                return True

        return False

    def _resolve_album_directory(self, album: dict[str, Any]) -> str:
        album_id = album["id"]
        album_name = album.get("albumName") or album.get("name") or album_id

        existing = self._state.get_album_mapping(album_id)
        if existing and self._config.behavior.freeze_album_directory:
            self._state.save_album_mapping(album_id, existing.target_relpath, album_name)
            return existing.target_relpath

        album_date = resolve_album_date(album)
        target_relpath = self._renderer.render_folder(
            album=album,
            album_date=album_date,
            album_title=album_name,
        )
        self._state.save_album_mapping(album_id, target_relpath, album_name)
        return target_relpath

    def _import_asset(
        self,
        album_id: str,
        album: dict[str, Any] | None,
        asset: dict[str, Any],
        album_directory: str | None,
        *,
        album_folder: str | None = None,
        aliases: list[str] | None = None,
    ) -> str:
        """Export one asset. `album_id` is the state scope; `album` is None for library exports.

        `aliases` are assets with identical bytes: a file exported for any of them
        counts as this asset's file, and they serve as download fallbacks.
        """
        asset_id = asset["id"]
        aliases = aliases or []

        if self._is_deleted_or_trashed_asset(asset):
            self._log.info("Skipping asset %s because it is marked deleted/trashed in Immich", asset_id)
            self._state.save_asset_import(album_id, asset_id, None, "skipped_deleted_asset")
            return "skipped"

        deduplication_mode = self._config.behavior.deduplication_mode
        record = self._state.get_asset_import(album_id, asset_id) if deduplication_mode != "none" else None

        if deduplication_mode != "none" and record and record.status == "imported" and record.target_relpath:
            target_path = self._config.paths.target_root / record.target_relpath
            if target_path.exists():
                return "skipped"

        # Library exports always reuse files exported under any scope (album or
        # library), so switching an existing profile between modes copies nothing twice.
        if deduplication_mode == "global" or (self._is_library and deduplication_mode != "none"):
            imported_elsewhere = next(
                (
                    candidate
                    for candidate_id in [asset_id, *aliases]
                    for candidate in self._state.get_imported_assets_anywhere(candidate_id)
                    if (candidate.album_id != album_id or candidate.asset_id != asset_id)
                    and candidate.target_relpath
                    and (self._config.paths.target_root / candidate.target_relpath).exists()
                ),
                None,
            )
            if imported_elsewhere is not None and imported_elsewhere.target_relpath:
                self._log.debug(
                    "Skipping asset %s for %s because it was already imported for %s%s",
                    asset_id,
                    _describe_scope(album_id),
                    _describe_scope(imported_elsewhere.album_id),
                    "" if imported_elsewhere.asset_id == asset_id else f" as identical asset {imported_elsewhere.asset_id}",
                )
                self._state.save_asset_import(album_id, asset_id, imported_elsewhere.target_relpath, "skipped_existing_asset")
                return "skipped"

        asset_date = resolve_asset_date(asset)
        original_filename = resolve_original_filename(asset)
        ext = resolve_extension(asset)

        try:
            target_path = self._resolve_target_path(
                album_id=album_id,
                album=album,
                asset_id=asset_id,
                asset=asset,
                asset_date=asset_date,
                album_directory=album_directory,
                original_filename=original_filename,
                ext=ext,
                record=record,
                album_folder=album_folder,
            )
        except TemplateRenderError as error:
            self._log.warning(
                "Skipping asset %s in %s because a template failed: %s", asset_id, _describe_scope(album_id), error
            )
            self._state.save_asset_import(album_id, asset_id, None, "skipped_template_error")
            return "skipped"

        if target_path is None:
            self._log.info("Skipping asset %s due to collision policy", asset_id)
            self._state.save_asset_import(album_id, asset_id, None, "skipped_conflict")
            return "conflict"

        if self._config.behavior.dry_run:
            self._log.info("Dry-run import %s -> %s", asset_id, target_path)
            return "imported"

        final_relpath = str(target_path.relative_to(self._config.paths.target_root))
        # When restoring a missing file to its recorded path, keep that path if the
        # download fails, so a later retry restores it there instead of rendering a new one.
        retry_relpath = final_relpath if record and record.target_relpath == final_relpath else None
        try:
            self._download_to_target(asset_id, target_path, asset_date, fallback_ids=aliases)
        except httpx.HTTPStatusError as error:
            status_code = error.response.status_code
            self._log.warning(
                "Skipping asset %s because Immich returned HTTP %s while downloading original",
                asset_id,
                status_code,
            )
            self._state.save_asset_import(album_id, asset_id, retry_relpath, f"skipped_download_http_{status_code}")
            return "failed"
        except httpx.HTTPError as error:
            self._log.warning("Skipping asset %s because download request failed: %s", asset_id, error)
            self._state.save_asset_import(album_id, asset_id, retry_relpath, "skipped_download_error")
            return "failed"

        self._state.save_asset_import(album_id, asset_id, final_relpath, "imported")
        self._log.info("Imported asset %s -> %s", asset_id, target_path)
        return "imported"

    # -- layout: all_albums ---------------------------------------------------------

    def _all_albums_entries(self, snapshot: LibrarySnapshot, asset_ids: list[str]) -> list[tuple[str, str]]:
        """(state scope, album folder) of every entry an asset (and its identical copies) should have."""
        settings = self._config.selection.album_folders
        albums = _merged_albums(snapshot, asset_ids)
        if not albums:
            return [(ALL_ALBUMS_FALLBACK_SCOPE_ID, settings.fallback)]
        return [(ALL_ALBUMS_SCOPE_PREFIX + album.id, album.name) for album in ordered_albums(albums, settings.priority)]

    def _export_to_all_albums(
        self, snapshot: LibrarySnapshot, asset: dict[str, Any], summary: SyncSummary, aliases: list[str] | None = None
    ) -> None:
        """Give an asset one file in every eligible album folder (or the fallback folder).

        The asset is downloaded at most once; every other entry is a hard link to a
        surviving copy. Recorded paths are kept: a missing file is recreated at its
        recorded path, and entries of albums the asset left are not touched.
        `aliases` are assets with identical bytes: their albums get an entry too,
        their files count as copies of this asset, and they are download fallbacks.
        """
        asset_id = asset["id"]
        aliases = aliases or []
        if self._is_deleted_or_trashed_asset(asset):
            self._log.info("Skipping asset %s because it is marked deleted/trashed in Immich", asset_id)
            summary.assets_skipped += 1
            return

        root = self._config.paths.target_root
        dry_run = self._config.behavior.dry_run
        # Every tracked file of this asset that still exists, under any scope.
        surviving: list[str] = []
        for candidate_id in [asset_id, *aliases]:
            for record in self._state.get_imported_assets_anywhere(candidate_id):
                if record.target_relpath and record.target_relpath not in surviving and (root / record.target_relpath).is_file():
                    surviving.append(record.target_relpath)

        asset_date = resolve_asset_date(asset)
        for scope, album_folder in self._all_albums_entries(snapshot, [asset_id, *aliases]):
            if any(self._has_entry(scope, alias) for alias in aliases):
                # An identical asset already has this album's entry: no second copy (no _01).
                summary.assets_skipped += 1
                continue
            record = self._state.get_asset_import(scope, asset_id)
            target_relpath: str | None = None
            if record and record.target_relpath:
                recorded = root / record.target_relpath
                if record.status == "imported" and recorded.exists():
                    summary.assets_skipped += 1
                    continue
                if record.status == "pending" and recorded.is_file():
                    # An earlier run created this entry but stopped before recording it.
                    # Entries are placed atomically and never over an existing name, so
                    # the file is complete and ours.
                    if not dry_run:
                        self._state.save_asset_import(scope, asset_id, record.target_relpath, "imported")
                    if record.target_relpath not in surviving:
                        surviving.append(record.target_relpath)
                    summary.assets_skipped += 1
                    continue
                if record.status == "imported" or not os.path.lexists(recorded):
                    # Missing file, or an earlier attempt that reserved this name: restore it there.
                    target_relpath = record.target_relpath

            if target_relpath is None:
                try:
                    folder = self.render_library_folder(asset, album_folder)
                    existing = next((path for path in surviving if Path(path).parent == Path(folder)), None)
                    if existing is not None:
                        # The asset already has a file in this folder (another album with the
                        # same folder name, or an earlier single-folder export): reuse it.
                        if not dry_run:
                            self._state.save_asset_import(scope, asset_id, existing, "imported")
                        summary.assets_skipped += 1
                        continue
                    target_path = self._resolve_target_path(
                        album_id=scope,
                        album=None,
                        asset_id=asset_id,
                        asset=asset,
                        asset_date=asset_date,
                        album_directory=folder,
                        original_filename=resolve_original_filename(asset),
                        ext=resolve_extension(asset),
                        record=None,
                    )
                except TemplateRenderError as error:
                    self._log.warning("Skipping asset %s for album folder %r because a template failed: %s", asset_id, album_folder, error)
                    if not dry_run:
                        self._state.save_asset_import(scope, asset_id, None, "skipped_template_error")
                    summary.assets_skipped += 1
                    continue
                if target_path is None:
                    self._log.info("Skipping asset %s in %s due to collision policy", asset_id, folder)
                    if not dry_run:
                        self._state.save_asset_import(scope, asset_id, None, "skipped_conflict")
                    summary.assets_conflicted += 1
                    continue
                target_relpath = target_path.relative_to(root).as_posix()

            result = self._create_entry(scope, asset_id, target_relpath, surviving, asset_date, aliases)
            if result == "download_failed":
                # Without a copy no other entry can be created either; the next run retries.
                summary.assets_failed += 1
                return
            if result == "imported":
                summary.assets_imported += 1
            elif result == "linked":
                summary.links_created += 1
            elif result == "copied":
                summary.copies_created += 1
            elif result == "link_failed":
                summary.links_failed += 1
            else:
                summary.assets_failed += 1
                continue
            if result != "link_failed":
                surviving.append(target_relpath)

    def _create_entry(
        self,
        scope: str,
        asset_id: str,
        target_relpath: str,
        surviving: list[str],
        asset_date: datetime,
        aliases: list[str] | None = None,
    ) -> str:
        """Create one entry from a surviving copy, or by downloading if there is none."""
        root = self._config.paths.target_root
        target_path = root / target_relpath
        sources = [path for path in surviving if path != target_relpath]

        if self._config.behavior.dry_run:
            if not sources:
                self._log.info("Dry-run import %s -> %s", asset_id, target_path)
                return "imported"
            self._log.info("Dry-run link %s: %s -> %s", asset_id, sources[0], target_relpath)
            return "linked"

        # Reserve the path before creating the file: if the process stops after the
        # file is placed but before it is recorded, the next run adopts it.
        self._state.save_asset_import(scope, asset_id, target_relpath, "pending")

        if not sources:
            try:
                self._download_to_target(asset_id, target_path, asset_date, fallback_ids=aliases or [])
            except httpx.HTTPStatusError as error:
                status_code = error.response.status_code
                self._log.warning(
                    "Skipping asset %s because Immich returned HTTP %s while downloading original", asset_id, status_code
                )
                self._state.save_asset_import(scope, asset_id, target_relpath, f"skipped_download_http_{status_code}")
                return "download_failed"
            except httpx.HTTPError as error:
                self._log.warning("Skipping asset %s because download request failed: %s", asset_id, error)
                self._state.save_asset_import(scope, asset_id, target_relpath, "skipped_download_error")
                return "download_failed"
            except FileExistsError:
                return self._entry_taken(scope, asset_id, target_relpath)
            self._state.save_asset_import(scope, asset_id, target_relpath, "imported")
            self._log.info("Imported asset %s -> %s", asset_id, target_path)
            return "imported"

        # Any copy may serve as the link source; copies on another filesystem cannot.
        unsupported: HardLinkUnsupported | None = None
        other_error: OSError | None = None
        for source in sources:
            try:
                link_without_overwrite(root / source, target_path)
            except FileExistsError:
                return self._entry_taken(scope, asset_id, target_relpath)
            except HardLinkUnsupported as error:
                unsupported = error
                continue
            except OSError as error:
                other_error = error
                continue
            self._state.save_asset_import(scope, asset_id, target_relpath, "imported")
            self._log.info("Linked asset %s: %s -> %s", asset_id, source, target_relpath)
            return "linked"

        if unsupported is None:
            self._log.warning("Could not link asset %s to %s: %s", asset_id, target_relpath, other_error)
            return "failed"
        if self._config.selection.album_folders.link_fallback != "copy":
            self._report_link_failure(asset_id, target_relpath, unsupported)
            # Keep the name reserved, so a later run creates the entry at the same path.
            self._state.save_asset_import(scope, asset_id, target_relpath, "skipped_link_unsupported")
            return "link_failed"
        for source in sources:
            try:
                self._copy_to_target(root / source, target_path)
            except FileExistsError:
                return self._entry_taken(scope, asset_id, target_relpath)
            except OSError as error:
                other_error = error
                continue
            self._state.save_asset_import(scope, asset_id, target_relpath, "imported")
            self._log.info("Copied asset %s: %s -> %s (hard link not possible)", asset_id, source, target_relpath)
            return "copied"
        self._log.warning("Could not copy asset %s to %s: %s", asset_id, target_relpath, other_error)
        return "failed"

    def _has_entry(self, scope: str, asset_id: str) -> bool:
        record = self._state.get_asset_import(scope, asset_id)
        return bool(
            record
            and record.status == "imported"
            and record.target_relpath
            and (self._config.paths.target_root / record.target_relpath).is_file()
        )

    def _entry_taken(self, scope: str, asset_id: str, target_relpath: str) -> str:
        """Another file took the name after it was chosen: release it; the next run picks a new one."""
        self._log.warning("Not creating %s for asset %s: the name was taken during the sync", target_relpath, asset_id)
        self._state.save_asset_import(scope, asset_id, None, "skipped_conflict")
        return "failed"

    def _report_link_failure(self, asset_id: str, target_relpath: str, error: OSError) -> None:
        if self._link_failure_reported:
            self._log.debug("Could not hard link asset %s to %s: %s", asset_id, target_relpath, error)
            return
        self._link_failure_reported = True
        self._log.warning(
            "Could not hard link asset %s to %s: %s. The target filesystem does not support hard links here; "
            "entries in further albums are not created. Set selection.album_folders.link_fallback: copy "
            "to store separate copies instead.",
            asset_id, target_relpath, error,
        )

    def _copy_to_target(self, source: Path, target_path: Path) -> None:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target_path.parent, suffix=".part", delete=False) as temporary:
            temporary_path = Path(temporary.name)
        try:
            shutil.copy2(source, temporary_path)
            place_without_overwrite(temporary_path, target_path)
        finally:
            temporary_path.unlink(missing_ok=True)

    def _is_deleted_or_trashed_asset(self, asset: dict[str, Any]) -> bool:
        # Immich may still return soft-deleted assets in album payloads; requesting
        # /assets/{id}/original for those can return HTTP 500.
        if asset.get("isTrashed") is True:
            return True

        deleted_at = asset.get("deletedAt")
        if deleted_at in (None, ""):
            return False
        return True

    def _resolve_target_path(
        self,
        *,
        album_id: str,
        album: dict[str, Any] | None,
        asset_id: str,
        asset: dict[str, Any],
        asset_date: datetime,
        album_directory: str | None,
        original_filename: str,
        ext: str,
        record: AssetImportRecord | None,
        album_folder: str | None = None,
    ) -> Path | None:
        if record and record.target_relpath:
            previous_path = self._config.paths.target_root / record.target_relpath
            if not previous_path.exists() or record.status == "imported":
                return previous_path

        directory = album_directory
        if directory is None and album is None:
            directory = self._renderer.render_asset_folder(asset=asset, asset_date=asset_date, album_folder=album_folder)
        elif directory is None:
            directory = self._renderer.render_asset_folder(
                asset=asset,
                asset_date=asset_date,
                album=album,
                album_date=resolve_album_date(album),
                album_title=album.get("albumName") or album.get("name") or album_id,
            )
        base_directory = self._config.paths.target_root / directory
        filename = self._renderer.render_filename(
            asset=asset,
            asset_date=asset_date,
            original_filename=original_filename,
            ext=ext,
            collision_suffix="",
        )
        candidate = base_directory / filename

        if self._config.behavior.collision_policy == "overwrite":
            return candidate
        if not os.path.lexists(candidate):
            return candidate
        if self._config.behavior.collision_policy == "skip":
            return None

        for index in range(1, 10_000):
            suffix = f"_{index:02d}"
            candidate = base_directory / self._renderer.render_filename(
                asset=asset,
                asset_date=asset_date,
                original_filename=original_filename,
                ext=ext,
                collision_suffix=suffix,
            )
            if not os.path.lexists(candidate):
                return candidate

        raise RuntimeError(f"Unable to find a collision-free target path for asset {asset_id} in {_describe_scope(album_id)}")

    def _download_to_target(
        self, asset_id: str, target_path: Path, asset_date: datetime, fallback_ids: list[str] | None = None
    ) -> None:
        """Download the original of `asset_id`, or, if Immich cannot serve it, of an identical asset."""
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target_path.parent, suffix=".part", delete=False) as temporary:
            temporary_path = Path(temporary.name)

        try:
            candidates = [asset_id, *(fallback_ids or [])]
            for index, candidate in enumerate(candidates):
                try:
                    self._client.download_asset(candidate, temporary_path)
                except httpx.HTTPError as error:
                    if index == len(candidates) - 1:
                        raise
                    self._log.warning(
                        "Cannot download asset %s (%s); trying its identical copy %s",
                        candidate, _describe_error(error), candidates[index + 1],
                    )
                    continue
                break
            if self._config.behavior.preserve_file_timestamps:
                timestamp = asset_date.timestamp()
                temporary_path.touch(exist_ok=True)
                temporary_path.chmod(0o644)
                os.utime(temporary_path, (timestamp, timestamp))

            if self._config.behavior.collision_policy == "overwrite":
                temporary_path.replace(target_path)
            else:
                place_without_overwrite(temporary_path, target_path)
        finally:
            if temporary_path.exists():
                temporary_path.unlink(missing_ok=True)


def _merged_albums(snapshot: LibrarySnapshot, asset_ids: list[str]) -> list[EligibleAlbum]:
    memberships = snapshot.memberships or {}
    return [album for asset_id in asset_ids for album in memberships.get(asset_id, [])]


def _describe_scope(scope_id: str) -> str:
    if scope_id.startswith(LIBRARY_SCOPE_ID):
        return "the library"
    return f"album {scope_id}"


def _describe_error(error: Exception, permissions: str = ALBUM_PERMISSIONS) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        hint = ""
        if status in {401, 403}:
            hint = f" (check the API key and its permissions: {permissions})"
        return f"Immich returned HTTP {status} for {error.request.method} {error.request.url.path}{hint}"
    return str(error) or error.__class__.__name__


def build_exporter(config: AppConfig, *, read_only_state: bool = False) -> tuple[AlbumExporter, ImmichClient, StateStore]:
    client = ImmichClient(
        config.immich.base_url,
        api_key=config.immich.api_key,
        access_token=config.immich.access_token,
        timeout=config.immich.request_timeout_seconds,
    )
    state = StateStore(config.paths.state_db_path, profile=config.profile, read_only=read_only_state)
    renderer = TemplateRenderer(
        config.templates.folder,
        config.templates.filename,
        asset_folder_template=config.templates.asset_folder,
    )
    exporter = AlbumExporter(config, client, state, renderer)
    return exporter, client, state


class SyncRunner:
    """Runs one exporter per user, sequentially, on a shared schedule.

    A failure for one user is logged and reported, but never stops the others.
    """

    def __init__(self, exporters: list[AlbumExporter], poll: PollConfig, resources: list[Any] | None = None) -> None:
        self._exporters = exporters
        self._poll = poll
        self._resources = resources or []

    def run_once(self) -> bool:
        succeeded = True
        for exporter in self._exporters:
            try:
                summary = exporter.run_once()
            except Exception as error:  # noqa: BLE001 - isolate users from each other
                succeeded = False
                label = f"user {exporter.name!r}" if exporter.name else "sync"
                logger.exception("Sync failed for %s: %s", label, _describe_error(error))
                continue
            succeeded = succeeded and summary.succeeded
        return succeeded

    def run_forever(self) -> None:
        while True:
            self.run_once()
            sleep_seconds = poll_delay_seconds(self._poll)
            logger.info("Next sync in %.1f seconds", sleep_seconds)
            time.sleep(sleep_seconds)

    def close(self) -> None:
        for resource in self._resources:
            resource.close()


def build_runner(configs: list[AppConfig]) -> SyncRunner:
    if not configs:
        raise ValueError("At least one configuration is required")

    exporters: list[AlbumExporter] = []
    resources: list[Any] = []
    try:
        for config in configs:
            exporter, client, state = build_exporter(config)
            exporters.append(exporter)
            resources.extend([state, client])
    except Exception:
        for resource in resources:
            resource.close()
        raise

    return SyncRunner(exporters, configs[0].poll, resources)
