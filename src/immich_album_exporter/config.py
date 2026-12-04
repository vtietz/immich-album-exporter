from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import os
import re
from typing import Any, Literal, cast

from croniter import CroniterBadCronError, croniter
from jinja2 import Environment, TemplateSyntaxError, meta
import yaml

from .metadata import parse_datetime


ENV_PATTERN = re.compile(r"\$\{([^}:]+)(?::([^}]*))?\}")
SelectionMode = Literal["owned", "shared", "owned_or_shared"]
SelectionSource = Literal["albums", "library"]
CollisionPolicy = Literal["append", "skip", "overwrite"]
DeduplicationMode = Literal["global", "album", "none"]
AlbumFolderLayout = Literal["single", "all_albums"]
LinkFallback = Literal["none", "copy"]


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def replacer(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default = match.group(2) or ""
            return os.getenv(var_name, default)

        return ENV_PATTERN.sub(replacer, value)

    if isinstance(value, list):
        return [_expand_env(item) for item in value]

    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}

    return value


def _parse_deduplication_mode(mode_value: Any) -> DeduplicationMode:
    if isinstance(mode_value, str) and mode_value.strip():
        normalized = mode_value.strip().lower()
        if normalized in {"global", "album", "none"}:
            return cast(DeduplicationMode, normalized)
        raise ValueError(
            f"Invalid behavior.deduplication_mode: {mode_value!r}. Expected one of: global, album, none"
        )

    return "global"


def _parse_selection_source(value: Any) -> SelectionSource:
    if value is None or (isinstance(value, str) and not value.strip()):
        return "albums"
    if isinstance(value, str) and value.strip().lower() in {"albums", "library"}:
        return cast(SelectionSource, value.strip().lower())
    raise ValueError(f"Invalid selection.source: {value!r}. Expected one of: albums, library")


ALBUM_TEMPLATE_VARIABLES = {"album", "album_date", "album_title", "album_slug", "album_display_title"}
ALBUM_FOLDER_VARIABLE = "album_folder"
DEFAULT_ALBUM_FOLDER_TEMPLATE = "{{ asset_date.strftime('%Y') }}/{{ album_folder }}"


def _template_variables(template: str, field_name: str) -> set[str]:
    try:
        return set(meta.find_undeclared_variables(Environment().parse(template)))
    except TemplateSyntaxError as error:
        raise ValueError(f"Invalid {field_name}: {error}") from error


def _parse_album_folders(value: Any) -> AlbumFoldersConfig:
    if value is None:
        return AlbumFoldersConfig()
    if not isinstance(value, dict):
        raise ValueError("Invalid selection.album_folders: expected a mapping")
    unknown = set(value) - {"enabled", "include_shared", "priority", "fallback", "layout", "link_fallback"}
    if unknown:
        raise ValueError(f"Invalid keys in selection.album_folders: {', '.join(sorted(map(str, unknown)))}")

    fallback = value.get("fallback", AlbumFoldersConfig().fallback)
    if not isinstance(fallback, str) or not fallback.strip(" ."):
        raise ValueError("Invalid selection.album_folders.fallback: expected a non-empty folder name")
    return AlbumFoldersConfig(
        enabled=_as_bool(value.get("enabled"), False),
        include_shared=_as_bool(value.get("include_shared"), False),
        priority=_parse_string_list(value.get("priority"), "selection.album_folders.priority"),
        fallback=fallback.strip(),
        layout=cast(
            AlbumFolderLayout,
            _parse_choice(value.get("layout"), "selection.album_folders.layout", ("single", "all_albums"), "single"),
        ),
        link_fallback=cast(
            LinkFallback,
            _parse_choice(value.get("link_fallback"), "selection.album_folders.link_fallback", ("none", "copy"), "none"),
        ),
    )


def _parse_choice(value: Any, field_name: str, choices: tuple[str, ...], default: str) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, str) and value.strip().lower() in choices:
        return value.strip().lower()
    raise ValueError(f"Invalid {field_name}: {value!r}. Expected one of: {', '.join(choices)}")


def _validate_library_source(config: AppConfig) -> None:
    """Reject settings that only make sense for album exports, instead of silently ignoring them."""
    selection = config.selection
    problems: list[str] = []
    if selection.include_album_ids:
        problems.append("selection.include_album_ids must be empty")
    if selection.exclude_album_ids:
        problems.append("selection.exclude_album_ids must be empty")
    if selection.start_date is not None:
        problems.append("selection.start_date filters albums and must be empty")
    if config.behavior.deduplication_mode == "none":
        problems.append("behavior.deduplication_mode must be global or album (none would export everything again on every run)")

    album_folders = selection.album_folders
    if album_folders.layout == "all_albums" and not album_folders.enabled:
        problems.append("selection.album_folders.layout: all_albums requires selection.album_folders.enabled: true")
    if album_folders.link_fallback != "none" and album_folders.layout != "all_albums":
        problems.append("selection.album_folders.link_fallback requires selection.album_folders.layout: all_albums")
    if album_folders.layout == "all_albums" and config.behavior.collision_policy == "overwrite":
        problems.append(
            "behavior.collision_policy must be append or skip with selection.album_folders.layout: all_albums "
            "(links never overwrite existing files)"
        )
    if album_folders.enabled and config.templates.asset_folder is None:
        config.templates.asset_folder = DEFAULT_ALBUM_FOLDER_TEMPLATE

    asset_folder = config.templates.asset_folder
    if asset_folder is None:
        problems.append("templates.asset_folder is required, for example \"{{ asset_date.strftime('%Y') }}\"")
    else:
        referenced = _template_variables(asset_folder, "templates.asset_folder")
        album_variables = sorted(referenced & ALBUM_TEMPLATE_VARIABLES)
        if album_variables:
            problems.append(
                "templates.asset_folder may not use album variables (" + ", ".join(album_variables) + ")"
                + (f"; use {ALBUM_FOLDER_VARIABLE} with selection.album_folders instead" if album_folders.enabled else "")
            )
        if album_folders.enabled and ALBUM_FOLDER_VARIABLE not in referenced:
            problems.append(
                f"selection.album_folders is enabled, so templates.asset_folder must use {ALBUM_FOLDER_VARIABLE}, "
                f"for example \"{DEFAULT_ALBUM_FOLDER_TEMPLATE}\""
            )
        if not album_folders.enabled and ALBUM_FOLDER_VARIABLE in referenced:
            problems.append(f"templates.asset_folder uses {ALBUM_FOLDER_VARIABLE}, which requires selection.album_folders.enabled: true")

    if problems:
        raise ValueError("selection.source is library, but " + "; ".join(problems))


def _parse_string_list(value: Any, field_name: str, default: list[str] | None = None) -> list[str]:
    if value is None:
        return list(default or [])

    if isinstance(value, list):
        parsed: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError(f"Invalid {field_name}: all entries must be strings")
            normalized = item.strip()
            if normalized:
                parsed.append(normalized)
        return parsed

    raise ValueError(f"Invalid {field_name}: expected a list of strings")


def _parse_optional_template(value: Any, field_name: str) -> str | None:
    """Treat a missing, null or blank template as "not configured"."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid {field_name}: expected a string")
    return value if value.strip() else None


@dataclass(slots=True)
class ImmichConfig:
    base_url: str
    api_key: str | None = None
    access_token: str | None = None
    request_timeout_seconds: int = 60


@dataclass(slots=True)
class AlbumFoldersConfig:
    """Album-aware folders for library exports (`selection.album_folders`)."""

    enabled: bool = False
    include_shared: bool = False
    priority: list[str] = field(default_factory=list)
    fallback: str = "No Album"
    # single: one folder per asset, chosen by `priority`. all_albums: a hard link in every eligible album folder.
    layout: AlbumFolderLayout = "single"
    # all_albums only: what to do when the filesystem cannot create a hard link.
    link_fallback: LinkFallback = "none"


@dataclass(slots=True)
class SelectionConfig:
    source: SelectionSource = "albums"
    mode: SelectionMode = "owned_or_shared"
    user_id: str | None = None
    start_date: datetime | None = None
    include_album_ids: list[str] = field(default_factory=list)
    exclude_album_ids: list[str] = field(default_factory=list)
    album_folders: AlbumFoldersConfig = field(default_factory=AlbumFoldersConfig)


@dataclass(slots=True)
class PollConfig:
    interval_seconds: int | None = 600
    cron: str | None = None

    def __post_init__(self) -> None:
        if self.cron is not None:
            self.cron = self.cron.strip() or None

        if self.interval_seconds is not None and self.interval_seconds <= 0:
            raise ValueError("poll.interval_seconds must be greater than 0")

        if self.interval_seconds is not None and self.cron is not None:
            raise ValueError("Configure only one of poll.interval_seconds or poll.cron")

        if self.interval_seconds is None and self.cron is None:
            raise ValueError("Configure either poll.interval_seconds or poll.cron")

        if self.cron is not None:
            try:
                croniter(self.cron, datetime.now().astimezone())
            except (CroniterBadCronError, ValueError) as error:
                raise ValueError(f"Invalid poll.cron expression: {self.cron!r}") from error


@dataclass(slots=True)
class PathsConfig:
    target_root: Path = Path("/target")
    state_db_path: Path = Path("/data/importer.db")


@dataclass(slots=True)
class TemplateConfig:
    folder: str = "{{ album_date.strftime('%Y') }}/{{ album_date.strftime('%Y-%m-%d') }} {{ album_display_title }}"
    filename: str = "{{ asset_date.strftime('%Y%m%d_%H%M%S') }}{{ collision_suffix }}{{ ext }}"
    asset_folder: str | None = None


@dataclass(slots=True)
class BehaviorConfig:
    collision_policy: CollisionPolicy = "append"
    freeze_album_directory: bool = True
    preserve_file_timestamps: bool = True
    deduplication_mode: DeduplicationMode = "global"
    ignored_album_patterns: list[str] = field(default_factory=lambda: ["#*"])
    dry_run: bool = False
    # Library exports: treat assets with identical original bytes as one asset.
    deduplicate_identical_assets: bool = True


@dataclass(slots=True)
class AppConfig:
    immich: ImmichConfig
    selection: SelectionConfig = field(default_factory=SelectionConfig)
    poll: PollConfig = field(default_factory=PollConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    templates: TemplateConfig = field(default_factory=TemplateConfig)
    behavior: BehaviorConfig = field(default_factory=BehaviorConfig)
    # Set only in multi-user mode; scopes state and prefixes log output.
    name: str | None = None

    @property
    def profile(self) -> str:
        return self.name or DEFAULT_PROFILE


DEFAULT_PROFILE = "default"
USER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
USER_OVERRIDABLE_SECTIONS = {"immich", "selection", "paths", "templates", "behavior"}


def load_configs(path: str | Path) -> list[AppConfig]:
    """Load one resolved config per user.

    Without a ``users`` key the file describes a single (unnamed) user, exactly as
    before. With ``users``, every entry is deep-merged over the top-level sections.
    """
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    expanded = _expand_env(raw)

    if "users" not in expanded:
        return [_build_app_config(expanded)]

    users_raw = expanded["users"]
    if not isinstance(users_raw, list) or not users_raw:
        raise ValueError("Invalid users: expected a non-empty list of user entries")

    base = {key: value for key, value in expanded.items() if key != "users"}
    base_target_root = Path((base.get("paths") or {}).get("target_root", "/target"))

    configs: list[AppConfig] = []
    seen_names: set[str] = set()
    for index, user_raw in enumerate(users_raw):
        if not isinstance(user_raw, dict):
            raise ValueError(f"Invalid users[{index}]: expected a mapping")

        name = user_raw.get("name")
        if not isinstance(name, str) or not USER_NAME_PATTERN.match(name):
            raise ValueError(
                f"Invalid users[{index}].name: {name!r}. Use letters, digits, '.', '_' or '-'"
            )
        if name in seen_names:
            raise ValueError(f"Duplicate user name: {name!r}")
        seen_names.add(name)

        unknown = set(user_raw) - USER_OVERRIDABLE_SECTIONS - {"name"}
        if unknown:
            raise ValueError(
                f"Invalid keys for user {name!r}: {', '.join(sorted(unknown))}. "
                f"Allowed: {', '.join(sorted(USER_OVERRIDABLE_SECTIONS))}"
            )

        overrides = {key: value for key, value in user_raw.items() if key != "name"}
        merged = _deep_merge(base, overrides)
        user_paths = overrides.get("paths") or {}
        if "target_root" not in user_paths:
            merged.setdefault("paths", {})
            merged["paths"] = {**(merged["paths"] or {}), "target_root": str(base_target_root / name)}

        try:
            configs.append(_build_app_config(merged, name=name))
        except (ValueError, KeyError) as error:
            raise ValueError(f"Invalid configuration for user {name!r}: {error}") from error

    _validate_distinct_target_roots(configs)
    return configs


def load_config(path: str | Path) -> AppConfig:
    """Load a single-user config. Use ``load_configs`` for files with ``users``."""
    configs = load_configs(path)
    if len(configs) != 1 or configs[0].name is not None:
        raise ValueError("Configuration defines users; use load_configs()")
    return configs[0]


def _deep_merge(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _validate_distinct_target_roots(configs: list[AppConfig]) -> None:
    roots = [(config.name, Path(os.path.normpath(config.paths.target_root))) for config in configs]
    for index, (name, root) in enumerate(roots):
        for other_name, other_root in roots[index + 1:]:
            if root == other_root or root in other_root.parents or other_root in root.parents:
                raise ValueError(
                    f"Users {name!r} and {other_name!r} have overlapping paths.target_root "
                    f"({root} and {other_root}); each user needs a separate target directory"
                )


def _build_app_config(expanded: dict[str, Any], name: str | None = None) -> AppConfig:
    immich_raw = expanded.get("immich", {})
    poll_raw = expanded.get("poll", {})
    api_key = immich_raw.get("api_key") or None
    access_token = immich_raw.get("access_token") or None

    if not api_key and not access_token:
        raise ValueError("Either immich.api_key or immich.access_token must be configured")

    config = AppConfig(
        immich=ImmichConfig(
            base_url=immich_raw["base_url"],
            api_key=api_key,
            access_token=access_token,
            request_timeout_seconds=int(immich_raw.get("request_timeout_seconds", 60)),
        ),
        selection=SelectionConfig(
            source=_parse_selection_source(expanded.get("selection", {}).get("source")),
            mode=expanded.get("selection", {}).get("mode", "owned_or_shared"),
            user_id=expanded.get("selection", {}).get("user_id") or None,
            start_date=parse_datetime(expanded.get("selection", {}).get("start_date")),
            include_album_ids=_parse_string_list(
                expanded.get("selection", {}).get("include_album_ids"),
                "selection.include_album_ids",
            ),
            exclude_album_ids=_parse_string_list(
                expanded.get("selection", {}).get("exclude_album_ids"),
                "selection.exclude_album_ids",
            ),
            album_folders=_parse_album_folders(expanded.get("selection", {}).get("album_folders")),
        ),
        poll=PollConfig(
            interval_seconds=(
                int(poll_raw["interval_seconds"])
                if "interval_seconds" in poll_raw and poll_raw.get("interval_seconds") is not None
                else (None if "interval_seconds" in poll_raw else 600)
            ),
            cron=poll_raw.get("cron"),
        ),
        paths=PathsConfig(
            target_root=Path(expanded.get("paths", {}).get("target_root", "/target")),
            state_db_path=Path(expanded.get("paths", {}).get("state_db_path", "/data/importer.db")),
        ),
        templates=TemplateConfig(
            folder=expanded.get("templates", {}).get("folder", TemplateConfig().folder),
            filename=expanded.get("templates", {}).get("filename", TemplateConfig().filename),
            asset_folder=_parse_optional_template(
                expanded.get("templates", {}).get("asset_folder"),
                "templates.asset_folder",
            ),
        ),
        behavior=BehaviorConfig(
            deduplication_mode=_parse_deduplication_mode(expanded.get("behavior", {}).get("deduplication_mode")),
            collision_policy=expanded.get("behavior", {}).get("collision_policy", "append"),
            freeze_album_directory=_as_bool(expanded.get("behavior", {}).get("freeze_album_directory"), True),
            preserve_file_timestamps=_as_bool(expanded.get("behavior", {}).get("preserve_file_timestamps"), True),
            ignored_album_patterns=_parse_string_list(
                expanded.get("behavior", {}).get("ignored_album_patterns"),
                "behavior.ignored_album_patterns",
                default=["#*"],
            ),
            dry_run=_as_bool(expanded.get("behavior", {}).get("dry_run"), False),
            deduplicate_identical_assets=_as_bool(
                expanded.get("behavior", {}).get("deduplicate_identical_assets"), True
            ),
        ),
        name=name,
    )
    if config.selection.source == "library":
        _validate_library_source(config)
    elif (folders := config.selection.album_folders).enabled or folders.layout != "single" or folders.link_fallback != "none":
        raise ValueError("selection.album_folders requires selection.source: library")
    return config
