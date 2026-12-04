"""Detect identical originals that Immich stores under different asset IDs.

The same photo can exist several times in Immich, for example once as an upload
and once in an external (family) library, or once in each of two accounts. Such
assets are grouped by the SHA-1 of their original bytes:

- A checksum Immich computed from the file content is used as is.
- External-library assets may only carry a path-based checksum
  (`checksumAlgorithm: sha1-path`). Their bytes are hashed instead, but only when
  their file size matches another candidate, and the result is cached.

Names, dates or sizes alone never make two assets identical.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from typing import Any, Callable


CONTENT_CHECKSUM_ALGORITHMS = {"sha1"}


@dataclass(slots=True)
class DuplicateGroup:
    """Assets with identical original bytes, most preferred first."""

    content_sha1: str
    members: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ids(self) -> list[str]:
        return [member["id"] for member in self.members]


def content_checksum(asset: dict[str, Any]) -> str | None:
    """The hex SHA-1 of the original bytes if Immich reports it, else None.

    Immich reports a content checksum unless the asset comes from an external
    library, where it may be derived from the file path. An explicit
    `checksumAlgorithm` other than `sha1` is never trusted; without that field,
    only checksums of uploaded (non-library) assets are.
    """
    algorithm = asset.get("checksumAlgorithm")
    if algorithm is not None:
        if str(algorithm).lower() not in CONTENT_CHECKSUM_ALGORITHMS:
            return None
    elif is_library_asset(asset):
        return None
    return normalize_sha1(asset.get("checksum"))


def normalize_sha1(value: Any) -> str | None:
    """Accept a base64 (Immich API) or hex SHA-1 and return it as lowercase hex."""
    if not isinstance(value, str) or not value:
        return None
    if len(value) == 40:
        try:
            bytes.fromhex(value)
        except ValueError:
            pass
        else:
            return value.lower()
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw.hex() if len(raw) == 20 else None


def is_library_asset(asset: dict[str, Any]) -> bool:
    """True for assets of an external library, as opposed to uploads."""
    return bool(asset.get("libraryId"))


def file_size(asset: dict[str, Any]) -> int | None:
    exif = asset.get("exifInfo")
    size = exif.get("fileSizeInByte") if isinstance(exif, dict) else None
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return None
    return size


def fingerprint(asset: dict[str, Any]) -> str:
    """Changes whenever Immich notices a change of the file; keys the hash cache."""
    return "|".join(
        str(asset.get(key) or "") for key in ("checksum", "fileModifiedAt", "originalPath")
    ) + f"|{file_size(asset)}"


def preference_key(asset: dict[str, Any], account_id: str) -> tuple[Any, ...]:
    """Own assets first, then uploads before library copies, online before offline, oldest upload first."""
    return (
        asset.get("ownerId") != account_id,
        is_library_asset(asset),
        asset.get("isOffline") is True,
        str(asset.get("createdAt") or "~"),
        asset["id"],
    )


def find_duplicate_groups(
    candidates: list[dict[str, Any]],
    account_id: str,
    hash_bytes: Callable[[dict[str, Any]], str | None],
) -> list[DuplicateGroup]:
    """Group candidates with identical bytes; only groups with an asset `account_id` owns.

    `hash_bytes` returns the hex SHA-1 of an asset's original bytes, or None if
    they cannot be read. It is only called for assets without a content checksum
    whose size matches another candidate (or is unknown).
    """
    unique = list({asset["id"]: asset for asset in candidates}.values())
    sizes: dict[int, int] = {}
    for asset in unique:
        size = file_size(asset)
        if size is not None:
            sizes[size] = sizes.get(size, 0) + 1

    by_hash: dict[str, list[dict[str, Any]]] = {}
    for asset in unique:
        digest = content_checksum(asset)
        if digest is None:
            if not asset.get("checksum"):
                # No checksum at all: nothing to verify against without downloading everything.
                continue
            size = file_size(asset)
            if size is not None and sizes.get(size, 0) < 2:
                continue
            digest = hash_bytes(asset)
            if digest is None:
                continue
        by_hash.setdefault(digest, []).append(asset)

    groups: list[DuplicateGroup] = []
    for digest, members in by_hash.items():
        if len(members) < 2 or not any(member.get("ownerId") == account_id for member in members):
            continue
        known_sizes = {size for size in map(file_size, members) if size is not None}
        if len(known_sizes) > 1:
            # Same checksum but different sizes: a stale checksum, not identical files.
            continue
        members.sort(key=lambda asset: preference_key(asset, account_id))
        groups.append(DuplicateGroup(content_sha1=digest, members=members))
    groups.sort(key=lambda group: group.members[0]["id"])
    return groups
