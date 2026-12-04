from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatch
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any

from croniter import croniter
import httpx

from .album_folders import EligibleAlbum, album_folder_for, lookup_album_memberships
from .config import AppConfig, PollConfig
from .immich_client import (
    AlbumIdentityError,
    EnumerationError,
    ImmichClient,
    LibraryEnumerationError,
    album_member_ids,
    album_owner_id,
)
from .metadata import parse_datetime, resolve_album_date, resolve_asset_date, resolve_extension, resolve_original_filename
from .moves import resume_pending_moves
from .state import AssetImportRecord, StateStore
from .template import TemplateRenderError, TemplateRenderer


logger = logging.getLogger(__name__)

# State scope (`asset_imports.album_id`) of assets exported with `selection.source: library`.
# Album IDs are UUIDs, so this can never collide with a real album.
LIBRARY_SCOPE_ID = "__library__"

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

    @property
    def name(self) -> str | None:
        return self._config.name

    @property
    def _is_library(self) -> bool:
        return self._config.selection.source == "library"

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
                    self._client, account_id, album_folders, self._config.behavior.ignored_album_patterns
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

    def album_folder(self, snapshot: LibrarySnapshot, asset_id: str) -> str | None:
        if snapshot.memberships is None:
            return None
        return album_folder_for(asset_id, snapshot.memberships, self._config.selection.album_folders)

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
        for asset in self.owned_assets(snapshot, summary):
            if asset["id"] in pending:
                self._log.warning("Skipping asset %s because a layout move for it is unfinished", asset["id"])
                summary.assets_failed += 1
                continue
            result = self._import_asset(
                LIBRARY_SCOPE_ID, None, asset, None, album_folder=self.album_folder(snapshot, asset["id"])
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
        elif summary.assets_failed or summary.assets_unverified:
            log = self._log.warning
        else:
            log = self._log.info
        if self._is_library:
            log(
                "Sync %s: source=library imported=%s skipped=%s conflicted=%s failed_downloads=%s "
                "not_owned=%s unverified_owner=%s failed_enumeration=%s",
                status,
                summary.assets_imported,
                summary.assets_skipped,
                summary.assets_conflicted,
                summary.assets_failed,
                summary.assets_not_owned,
                summary.assets_unverified,
                summary.library_failed,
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
    ) -> str:
        """Export one asset. `album_id` is the state scope; `album` is None for library exports."""
        asset_id = asset["id"]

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
                    for candidate in self._state.get_imported_assets_anywhere(asset_id)
                    if candidate.album_id != album_id
                    and candidate.target_relpath
                    and (self._config.paths.target_root / candidate.target_relpath).exists()
                ),
                None,
            )
            if imported_elsewhere is not None and imported_elsewhere.target_relpath:
                self._log.debug(
                    "Skipping asset %s for %s because it was already imported for %s",
                    asset_id,
                    _describe_scope(album_id),
                    _describe_scope(imported_elsewhere.album_id),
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
            self._download_to_target(asset_id, target_path, asset_date)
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
        if not candidate.exists():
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
            if not candidate.exists():
                return candidate

        raise RuntimeError(f"Unable to find a collision-free target path for asset {asset_id} in {_describe_scope(album_id)}")

    def _download_to_target(self, asset_id: str, target_path: Path, asset_date: datetime) -> None:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target_path.parent, suffix=".part", delete=False) as temporary:
            temporary_path = Path(temporary.name)

        try:
            self._client.download_asset(asset_id, temporary_path)
            if self._config.behavior.preserve_file_timestamps:
                timestamp = asset_date.timestamp()
                temporary_path.touch(exist_ok=True)
                temporary_path.chmod(0o644)
                os.utime(temporary_path, (timestamp, timestamp))

            if self._config.behavior.collision_policy == "overwrite":
                temporary_path.replace(target_path)
            else:
                if target_path.exists():
                    raise FileExistsError(f"Refusing to overwrite existing file: {target_path}")
                temporary_path.rename(target_path)
        finally:
            if temporary_path.exists():
                temporary_path.unlink(missing_ok=True)


def _describe_scope(scope_id: str) -> str:
    return "the library" if scope_id == LIBRARY_SCOPE_ID else f"album {scope_id}"


def _describe_error(error: Exception, permissions: str = ALBUM_PERMISSIONS) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        hint = ""
        if status in {401, 403}:
            hint = f" (check the API key and its permissions: {permissions})"
        return f"Immich returned HTTP {status} for {error.request.method} {error.request.url.path}{hint}"
    return str(error) or error.__class__.__name__


def build_exporter(config: AppConfig) -> tuple[AlbumExporter, ImmichClient, StateStore]:
    client = ImmichClient(
        config.immich.base_url,
        api_key=config.immich.api_key,
        access_token=config.immich.access_token,
        timeout=config.immich.request_timeout_seconds,
    )
    state = StateStore(config.paths.state_db_path, profile=config.profile)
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
