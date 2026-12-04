"""Album membership lookup for library exports with `selection.album_folders`.

The library stays the source of truth for *what* is exported; album membership
only decides the `album_folder` of each asset.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
from typing import Any

from .config import AlbumFoldersConfig
from .immich_client import AlbumIdentityError, ImmichClient, album_owner_id


@dataclass(frozen=True, slots=True)
class EligibleAlbum:
    id: str
    name: str


def album_name(album: dict[str, Any]) -> str:
    return str(album.get("albumName") or album.get("name") or album.get("id") or "")


def lookup_album_memberships(
    client: ImmichClient,
    account_id: str,
    settings: AlbumFoldersConfig,
    ignored_patterns: list[str],
) -> dict[str, list[EligibleAlbum]]:
    """Return the eligible albums of every asset that is in at least one.

    Eligible albums are owned by `account_id`, or, with `include_shared`, shared
    with it. Albums matching `ignored_patterns` are not eligible. Any failure
    raises (`EnumerationError` or `httpx.HTTPError`): a partial result could put
    an asset into the fallback folder although it is in an album that failed.
    """
    mode = "owned_or_shared" if settings.include_shared else "owned"
    memberships: dict[str, list[EligibleAlbum]] = {}
    for stub in client.list_albums(mode):
        name = album_name(stub)
        if any(fnmatch(name, pattern) for pattern in ignored_patterns):
            continue
        album = client.get_album(stub["id"])
        owner_id = album_owner_id(album)
        if owner_id is None:
            raise AlbumIdentityError(f"Album {album['id']} has no recognizable owner")
        if owner_id != account_id and not settings.include_shared:
            continue

        eligible = EligibleAlbum(id=album["id"], name=album_name(album))
        for asset in client.get_album_assets(album):
            memberships.setdefault(asset["id"], []).append(eligible)
    return memberships


def ordered_albums(albums: list[EligibleAlbum], priority: list[str]) -> list[EligibleAlbum]:
    """Sort albums deterministically: priority list first, then name, then ID. Duplicates are dropped."""
    ranks = {name.strip().casefold(): index for index, name in reversed(list(enumerate(priority)))}

    def key(album: EligibleAlbum) -> tuple[int, str, str]:
        folded = album.name.strip().casefold()
        return (ranks.get(folded, len(priority)), folded, album.id)

    unique = {album.id: album for album in albums}
    return sorted(unique.values(), key=key)


def choose_album(albums: list[EligibleAlbum], priority: list[str]) -> EligibleAlbum:
    """Pick one album deterministically: priority list first, then name, then ID."""
    return ordered_albums(albums, priority)[0]


def album_folder_for(
    asset_id: str,
    memberships: dict[str, list[EligibleAlbum]],
    settings: AlbumFoldersConfig,
) -> str:
    albums = memberships.get(asset_id)
    if not albums:
        return settings.fallback
    return choose_album(albums, settings.priority).name
