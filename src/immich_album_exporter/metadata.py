from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
import mimetypes
import re
from typing import Any, Iterable


ANDROID_TIMESTAMP_FILENAME_RE = re.compile(r"^(\d{8})_(\d{6})(?:\.[^.]+)?$", re.IGNORECASE)


def _iter_candidates(asset: dict[str, Any], paths: Iterable[tuple[str, ...]]) -> Iterable[Any]:
    for path in paths:
        current: Any = asset
        for key in path:
            if not isinstance(current, dict) or key not in current:
                current = None
                break
            current = current[key]
        if current not in (None, ""):
            yield current


def parse_datetime(value: str | date | datetime | None) -> datetime | None:
    local_tz = datetime.now().astimezone().tzinfo
    if local_tz is None:
        return None

    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(local_tz) if value.tzinfo else value.replace(tzinfo=local_tz)
    if isinstance(value, date):
        # Unquoted YAML dates (`start_date: 2026-01-01`) arrive as `date` objects.
        return datetime(value.year, value.month, value.day, tzinfo=local_tz)

    normalized = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed.astimezone(local_tz) if parsed.tzinfo else parsed.replace(tzinfo=local_tz)


def _parse_datetime_from_android_filename(filename: str | None) -> datetime | None:
    if not filename:
        return None

    match = ANDROID_TIMESTAMP_FILENAME_RE.match(Path(filename).name)
    if not match:
        return None

    date_part, time_part = match.groups()
    try:
        parsed = datetime.strptime(f"{date_part}_{time_part}", "%Y%m%d_%H%M%S")
    except ValueError:
        return None
    return parse_datetime(parsed)


def resolve_asset_date(asset: dict[str, Any]) -> datetime:
    filename_candidate = next(
        _iter_candidates(
            asset,
            [
                ("originalFileName",),
                ("fileName",),
                ("filename",),
                ("originalPath",),
            ],
        ),
        None,
    )
    from_filename = _parse_datetime_from_android_filename(str(filename_candidate) if filename_candidate else None)
    if from_filename:
        return from_filename

    candidates = [
        ("exifInfo", "dateTimeOriginal"),
        ("exifInfo", "dateTimeDigitized"),
        ("exifInfo", "dateTime"),
        ("fileCreatedAt",),
        ("localDateTime",),
        ("createdAt",),
        ("updatedAt",),
    ]
    for candidate in _iter_candidates(asset, candidates):
        parsed = parse_datetime(candidate)
        if parsed:
            return parsed
    return datetime.now().astimezone()


def resolve_album_date(album: dict[str, Any]) -> datetime:
    candidates = [
        ("startDate",),
        ("createdAt",),
        ("updatedAt",),
    ]
    for candidate in _iter_candidates(album, candidates):
        parsed = parse_datetime(candidate)
        if parsed:
            return parsed
    return datetime.now().astimezone()


def resolve_original_filename(asset: dict[str, Any]) -> str:
    original_name = next(
        _iter_candidates(
            asset,
            [
                ("originalFileName",),
                ("fileName",),
                ("filename",),
            ],
        ),
        None,
    )
    if original_name:
        return str(original_name)

    original_path = next(_iter_candidates(asset, [("originalPath",)]), None)
    if original_path:
        return Path(str(original_path)).name

    guessed_ext = resolve_extension(asset)
    return f"{asset.get('id', 'asset')}{guessed_ext}"


def resolve_extension(asset: dict[str, Any]) -> str:
    original_name = next(
        _iter_candidates(asset, [("originalFileName",), ("fileName",), ("filename",)]),
        None,
    )
    if original_name:
        suffix = Path(str(original_name)).suffix
        if suffix:
            return suffix.lower()

    mime_type = next(_iter_candidates(asset, [("originalMimeType",), ("mimeType",), ("mime",)]), None)
    if mime_type:
        guessed = mimetypes.guess_extension(str(mime_type), strict=False)
        if guessed:
            return guessed.lower()

    asset_type = str(asset.get("type", "")).upper()
    if asset_type == "VIDEO":
        return ".mp4"
    return ".jpg"
