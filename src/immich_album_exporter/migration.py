"""`migrate-layout`: move existing library exports into the current folder layout.

Files are moved, never downloaded again, and their tracked paths are updated.
Without `apply` the migration only reports what it would do.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

from .config import CollisionPolicy
from .exporter import LIBRARY_SCOPE_ID, AlbumExporter
from .moves import finish_move, resume_pending_moves
from .state import PendingMove, StateStore
from .template import TemplateRenderError


@dataclass(slots=True)
class MigrationSummary:
    moved: int = 0
    in_place: int = 0
    # Destination name was taken; resolved with a collision suffix or left in place.
    collisions: int = 0
    left_in_place: int = 0
    not_exported: int = 0
    resumed: int = 0
    failed: int = 0
    enumeration_failed: bool = False
    skipped_profile: bool = False

    @property
    def succeeded(self) -> bool:
        return not self.enumeration_failed and self.failed == 0


def migrate_layout(exporter: AlbumExporter, state: StateStore, *, apply: bool) -> MigrationSummary:
    config = exporter.config
    log = exporter.log
    root = config.paths.target_root
    summary = MigrationSummary()
    verb = "Moved" if apply else "Would move"

    if config.selection.source != "library":
        log.info("Skipping layout migration: only profiles with selection.source: library can be migrated")
        summary.skipped_profile = True
        return summary

    if config.selection.album_folders.enabled and config.selection.album_folders.layout == "all_albums":
        log.info(
            "Skipping layout migration: with album_folders.layout: all_albums, sync links existing files "
            "into every album folder itself"
        )
        summary.skipped_profile = True
        return summary

    # Enumerate first: if that fails, nothing is touched, not even unfinished moves.
    snapshot = exporter.enumerate_library()
    if snapshot is None:
        summary.enumeration_failed = True
        _log_summary(exporter, summary, apply)
        return summary

    if apply:
        summary.resumed = resume_pending_moves(state, root, LIBRARY_SCOPE_ID, log).completed
    unfinished = {move.asset_id: move for move in state.pending_moves()}
    for move in unfinished.values():
        if apply:
            # resume_pending_moves already logged why it could not finish.
            summary.failed += 1
        else:
            log.info("Would resume unfinished move of asset %s: %s -> %s", move.asset_id, move.old_relpath, move.new_relpath)
            summary.resumed += 1

    # Paths planned as destinations, and sources planned to be moved away. Apply
    # moves files one by one, so preview must account for both to plan the same way.
    reserved: set[Path] = set()
    vacated: set[Path] = set()
    if not apply:
        vacated.update(root / move.old_relpath for move in unfinished.values())
        reserved.update(root / move.new_relpath for move in unfinished.values())
    for asset in exporter.owned_assets(snapshot):
        asset_id = asset["id"]
        if asset_id in unfinished:
            continue
        current_relpath = _current_relpath(state, asset_id, root)
        if current_relpath is None:
            summary.not_exported += 1
            continue

        try:
            folder = exporter.render_library_folder(asset, exporter.album_folder(snapshot, asset_id))
        except TemplateRenderError as error:
            log.warning("Cannot migrate asset %s because a template failed: %s", asset_id, error)
            summary.failed += 1
            continue

        current_path = root / current_relpath
        if Path(current_relpath).parent == Path(folder):
            summary.in_place += 1
            continue

        destination = _free_destination(
            root / folder, current_path.name, reserved, vacated, config.behavior.collision_policy
        )
        if destination is None:
            summary.collisions += 1
            summary.left_in_place += 1
            log.warning(
                "Collision: %s already exists; asset %s stays at %s (collision_policy is not append)",
                Path(folder) / current_path.name, asset_id, current_relpath,
            )
            continue
        new_relpath = destination.relative_to(root).as_posix()
        if destination.name != current_path.name:
            summary.collisions += 1
            log.info("Collision: %s already exists; using %s", Path(folder) / current_path.name, new_relpath)
        reserved.add(destination)

        if apply and not _apply_move(state, root, PendingMove(asset_id, current_relpath, new_relpath), summary, log):
            continue
        vacated.add(current_path)
        log.info("%s asset %s: %s -> %s", verb, asset_id, current_relpath, new_relpath)
        summary.moved += 1

    _log_summary(exporter, summary, apply)
    return summary


def _apply_move(state: StateStore, root: Path, move: PendingMove, summary: MigrationSummary, log: Any) -> bool:
    state.begin_move(move.asset_id, move.old_relpath, move.new_relpath)
    try:
        finish_move(state, root, move, LIBRARY_SCOPE_ID)
    except FileExistsError:
        state.abandon_move(move)
        summary.collisions += 1
        summary.left_in_place += 1
        log.warning("Collision: %s appeared during the migration; asset %s stays at %s", move.new_relpath, move.asset_id, move.old_relpath)
        return False
    except OSError as error:
        # Keep the journal entry if the destination was created (for example the
        # link succeeded but unlinking the source failed): recovery finishes the move.
        if not os.path.lexists(root / move.new_relpath):
            state.abandon_move(move)
        summary.failed += 1
        log.error("Could not move asset %s to %s: %s", move.asset_id, move.new_relpath, error)
        return False
    return True


def _current_relpath(state: StateStore, asset_id: str, root: Path) -> str | None:
    """The tracked file of an asset that still exists: the library record first, then any other export."""
    record = state.get_asset_import(LIBRARY_SCOPE_ID, asset_id)
    if record and record.target_relpath and (root / record.target_relpath).is_file():
        return record.target_relpath
    for candidate in state.get_imported_assets_anywhere(asset_id):
        if candidate.target_relpath and (root / candidate.target_relpath).is_file():
            return candidate.target_relpath
    return None


def _free_destination(
    directory: Path, name: str, reserved: set[Path], vacated: set[Path], policy: CollisionPolicy
) -> Path | None:
    def free(path: Path) -> bool:
        # lexists: a dangling symlink occupies the name, too.
        return path not in reserved and (path in vacated or not os.path.lexists(path))

    candidate = directory / name
    if free(candidate):
        return candidate
    if policy != "append":
        # A migration never overwrites, and `skip` means: leave the file where it is.
        return None
    stem, ext = Path(name).stem, Path(name).suffix
    for index in range(1, 10_000):
        candidate = directory / f"{stem}_{index:02d}{ext}"
        if free(candidate):
            return candidate
    return None


def _log_summary(exporter: AlbumExporter, summary: MigrationSummary, apply: bool) -> None:
    log = exporter.log.info if summary.succeeded else exporter.log.error
    log(
        "Layout migration %s: %s=%s in_place=%s collisions=%s left_in_place=%s not_exported=%s %s=%s failed=%s%s",
        "applied" if apply else "preview (nothing changed; rerun with --apply)",
        "moved" if apply else "would_move",
        summary.moved,
        summary.in_place,
        summary.collisions,
        summary.left_in_place,
        summary.not_exported,
        "resumed" if apply else "would_resume",
        summary.resumed,
        summary.failed,
        " failed_enumeration=1" if summary.enumeration_failed else "",
    )
