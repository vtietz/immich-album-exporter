"""`duplicates-report`: list identical originals and their exported files, without changing anything.

One CSV row per exported file of a duplicate group (or per member without a file).
`action` suggests how to reconcile existing folders by hand:

- keep: the one file of the group in its folder (preferably the preferred asset's).
- remove_copy: a second, separate copy in the same folder (e.g. the `_01` file).
- remove_link: a second name in the same folder that is a hard link of the kept file.
- modified: the file's bytes differ from the original (edited or replaced locally);
  never suggested for removal.
- not_exported: the asset has no exported file.

Every exported file is hashed and compared with the group's SHA-1 before any
removal is suggested. The report writes nothing, not even to the state database.

Sync never removes these files itself, and it does not recreate removed ones as
long as an identical copy remains in the folder.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath
from typing import IO

from .duplicates import content_checksum, is_library_asset
from .exporter import AlbumExporter
from .metadata import resolve_original_filename
from .state import StateStore


COLUMNS = [
    "user", "group_sha1", "asset_id", "preferred", "owner", "source", "checksum",
    "original_file_name", "file", "action",
]


@dataclass(slots=True)
class ReportResult:
    groups: int = 0
    redundant_files: int = 0
    failed: bool = False
    skipped_profile: bool = False


def duplicates_report(exporter: AlbumExporter, state: StateStore, output: IO[str]) -> ReportResult:
    """Write the rows of one profile; the caller writes the header (`write_header`)."""
    config = exporter.config
    log = exporter.log
    result = ReportResult()
    if config.selection.source != "library":
        log.info("Skipping duplicates report: only profiles with selection.source: library are checked")
        result.skipped_profile = True
        return result

    snapshot = exporter.enumerate_library()
    if snapshot is None:
        result.failed = True
        return result

    groups = exporter.find_duplicates(snapshot, exporter.owned_assets(snapshot), force=True, read_only=True)
    root = config.paths.target_root
    writer = csv.DictWriter(output, fieldnames=COLUMNS)

    for group in groups:
        result.groups += 1
        preferred_id = group.members[0]["id"]
        files: list[tuple[str, str]] = []  # (asset id, relpath)
        for member in group.members:
            for record in state.get_imported_assets_anywhere(member["id"]):
                relpath = record.target_relpath
                if relpath and (root / relpath).is_file() and relpath not in {path for _, path in files}:
                    files.append((member["id"], relpath))

        actions = _suggest_actions(root, files, preferred_id, group.content_sha1)
        for member in group.members:
            base = {
                "user": config.name or "",
                "group_sha1": group.content_sha1,
                "asset_id": member["id"],
                "preferred": "yes" if member["id"] == preferred_id else "no",
                "owner": "self" if member.get("ownerId") == snapshot.account_id else f"other:{member.get('ownerId')}",
                "source": "external_library" if is_library_asset(member) else "upload",
                "checksum": "immich" if content_checksum(member) else "hashed",
                "original_file_name": resolve_original_filename(member),
            }
            member_files = [path for asset_id, path in files if asset_id == member["id"]]
            if not member_files:
                writer.writerow({**base, "file": "", "action": "not_exported"})
            for path in member_files:
                action = actions[path]
                if action.startswith("remove_"):
                    result.redundant_files += 1
                writer.writerow({**base, "file": path, "action": action})

    log.info(
        "Duplicates report: %s group(s) of identical originals, %s redundant file(s) in shared folders",
        result.groups, result.redundant_files,
    )
    return result


def write_header(output: IO[str]) -> None:
    csv.DictWriter(output, fieldnames=COLUMNS).writeheader()


def _suggest_actions(root: Path, files: list[tuple[str, str]], preferred_id: str, content_sha1: str) -> dict[str, str]:
    actions: dict[str, str] = {}
    by_folder: dict[str, list[tuple[str, str]]] = {}
    for asset_id, path in files:
        if _sha1_file(root / path) != content_sha1:
            actions[path] = "modified"
            continue
        by_folder.setdefault(str(PurePosixPath(path).parent), []).append((asset_id, path))

    for entries in by_folder.values():
        # Keep the preferred asset's file, then the shortest (unsuffixed) name.
        entries.sort(key=lambda entry: (entry[0] != preferred_id, len(entry[1]), entry[1]))
        kept = entries[0][1]
        actions[kept] = "keep"
        for _, path in entries[1:]:
            actions[path] = "remove_link" if os.path.samefile(root / kept, root / path) else "remove_copy"
    return actions


def _sha1_file(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
