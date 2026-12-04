# Configuration Reference

This document explains every supported setting in `config/config.yml`.

The exporter loads YAML configuration, expands environment variable expressions of the form `${NAME}` or `${NAME:default}`, and then applies defaults for any omitted fields.

## Complete Example

```yaml
immich:
  base_url: ${IMMICH_BASE_URL:http://immich-server:2283/api}
  api_key: ${IMMICH_API_KEY:}
  access_token: ${IMMICH_ACCESS_TOKEN:}
  request_timeout_seconds: 60

selection:
  source: albums
  mode: owned_or_shared
  user_id: ${IMMICH_SELECTION_USER_ID:}
  start_date: ${IMMICH_SELECTION_START_DATE:}
  include_album_ids: []
  exclude_album_ids: []

poll:
  interval_seconds: 600
  # To use cron scheduling instead, set interval_seconds: null and uncomment cron.
  # cron: "*/10 * * * *"

paths:
  target_root: /target
  state_db_path: /data/importer.db

templates:
  folder: "{{ album_date.strftime('%Y') }}/{{ album_date.strftime('%Y-%m-%d') }} {{ album_display_title }}"
  filename: "{{ asset_date.strftime('%Y%m%d_%H%M%S') }}{{ collision_suffix }}{{ ext }}"

behavior:
  collision_policy: append
  freeze_album_directory: true
  preserve_file_timestamps: true
  deduplication_mode: global
  ignored_album_patterns:
    - "#*"
  dry_run: false
```

## immich

### `immich.base_url`

The Immich API base URL.

- Required: yes
- Type: string
- Default: none
- Example: `http://immich-server:2283/api`

Use the API root, not the web UI root.

### `immich.api_key`

Immich API key used for authentication.

- Required: yes, unless `immich.access_token` is set
- Type: string
- Default: empty

Immich API keys are user-scoped. The key belongs to the user account that created it, so the exporter can only access albums and assets visible to that account.

Required permissions for album exports (`selection.source: albums`, the default):

- `album.read`: list albums and read album details
- `asset.read`: enumerate album assets via `POST /api/search/metadata`; required for Immich v3, which no longer embeds assets in album responses
- `asset.download`: download original files

Required permissions for library exports (`selection.source: library`):

- `user.read`: identify the account behind the key (`GET /api/users/me`), so that only assets it owns are exported
- `asset.read`: enumerate the library via `POST /api/search/metadata`
- `asset.download`: download original files

`album.read` is not needed for library exports, unless [album folders](#album-folders) are enabled. A key with all four permissions works for both modes.

The exporter does not need write, delete, or admin permissions. If `asset.read` is missing on Immich v3, populated albums are reported as failed (never as empty) and `sync-once` exits with status `1`.

In normal setups, use an API key and leave `immich.access_token` empty.

If both are present, the exporter sends both headers, but in normal use you should choose one authentication method.

### `immich.access_token`

Immich bearer token used for authentication.

- Required: yes, unless `immich.api_key` is set
- Type: string
- Default: empty

This is an alternative to `immich.api_key`, not an additional secret you need alongside it.

### `immich.request_timeout_seconds`

HTTP timeout for Immich API requests.

- Required: no
- Type: integer
- Default: `60`

Increase this if your server is slow or large original downloads take longer to begin.

## selection

### `selection.source`

Chooses what a profile exports.

- Required: no
- Type: `albums` or `library`
- Default: `albums`

Behavior:

- `albums`: export the albums picked by `selection.mode` and the other album filters below. This is the behavior of all earlier releases.
- `library`: export every photo and video owned by the account behind the profile's credentials, whether or not it is in an album. See [Library exports](#library-exports).

### `selection.mode`

Controls which albums are considered visible for export. Ignored when `selection.source` is `library`.

- Required: no
- Type: `owned`, `shared`, or `owned_or_shared`
- Default: `owned_or_shared`

Behavior:

- `owned`: export albums owned by the configured user
- `shared`: export albums shared with the configured user
- `owned_or_shared`: export both

These semantics are the same on Immich v2 and v3. On v3 the album list is requested with `isOwned`/`isShared`, because v3 ignores the older `shared` query parameter. Album owners and members are read from either response shape: v2 `ownerId`, or the v3 `albumUsers` entry with role `owner`. When `selection.user_id` is set and an album's owner cannot be determined, that album is reported as failed rather than included.

### `selection.user_id`

Optional Immich user ID used with `selection.mode`.

- Required: no
- Type: string
- Default: empty

This is a single user ID, not an array.

If omitted, the exporter works with whatever albums are visible to the authenticated account. It does not bypass Immich visibility rules and it does not automatically see albums from every user on the server.

If you need finer selection across multiple albums, use `selection.include_album_ids` and `selection.exclude_album_ids`.

With `selection.source: library`, `selection.user_id` is optional and acts as a safety check: if it is set and the credentials belong to a different user, the run fails before anything is downloaded. This catches an API key that was pasted into the wrong profile.

### `selection.start_date`

Only export albums whose `createdAt` is on or after this timestamp.

- Required: no
- Type: ISO date or ISO datetime string
- Default: empty

Examples:

- `2026-01-01`
- `2026-01-01T00:00:00Z`

Notes:

- The filter is applied to album `createdAt`, not asset timestamps.
- If this setting is enabled and an album has no `createdAt`, that album is skipped.

### `selection.include_album_ids`

Optional allowlist of album IDs.

- Required: no
- Type: list of strings
- Default: `[]`

If non-empty, only albums in this list are considered.

### `selection.exclude_album_ids`

Optional denylist of album IDs.

- Required: no
- Type: list of strings
- Default: `[]`

Albums in this list are skipped even if they otherwise match the selection mode.

## Library exports

With `selection.source: library`, a profile backs up the whole library of its own Immich account, including assets that are in no album. Each profile uses its own API key, target directory and export history.

```yaml
users:
  - name: juliane.kluge
    immich:
      api_key: ${IMMICH_JULIANE_API_KEY:}
    selection:
      source: library
    paths:
      target_root: /juliane-pictures
      state_db_path: /data/juliane-year.db
    templates:
      asset_folder: "{{ asset_date.strftime('%Y') }}"
      filename: "{{ original_stem }}{{ collision_suffix }}{{ ext }}"
    behavior:
      deduplication_mode: global
```

### What is exported

The exporter reads the account behind the credentials (`GET /api/users/me`) and then enumerates the library page by page through `POST /api/search/metadata`, without an album filter.

| Asset | Exported? |
| --- | --- |
| Timeline photos and videos owned by the account | yes |
| Archived assets owned by the account | yes |
| Assets in several albums | yes, once |
| External-library assets owned by the account | yes |
| Partner assets (shown in the timeline through partner sharing) | no, owned by another account |
| Assets of other users in shared albums | no, not part of the library search |
| Trashed or deleted assets | no |
| Locked-folder assets | no. Immich returns them only to a session unlocked with the PIN code, and the exporter does not request them |
| Hidden assets (the video part of a Live Photo) | no. The still image is exported, the motion video is not. Album exports behave the same way |

Before downloading, every asset's `ownerId` is compared with the account's ID. Assets owned by another account are skipped and counted as `not_owned`. An asset whose owner Immich does not report is skipped with a warning and counted as `unverified_owner`.

### Settings that do not apply

Library exports have no album. Therefore:

- `templates.asset_folder` is required. It may use `asset` and `asset_date`, but not the album variables (`album`, `album_date`, `album_title`, `album_slug`, `album_display_title`).
- `selection.include_album_ids`, `selection.exclude_album_ids` and `selection.start_date` must be empty. They are rejected rather than silently ignored.
- `behavior.deduplication_mode` must be `global` or `album`. `none` is rejected, because it would download the whole library again on every run.
- `selection.mode`, `templates.folder` and `behavior.freeze_album_directory` are ignored. `behavior.ignored_album_patterns` is ignored unless [album folders](#album-folders) are enabled.

In multi-user configs, a user inherits these settings from the top level. Override them in the user entry if the top level sets album filters, for example with `include_album_ids: []`.

### Failures and retries

- The library is enumerated completely before anything is downloaded. If a page fails (HTTP or network error, missing permission, malformed response), nothing is downloaded, the run summary shows `failed_enumeration=1`, and `sync-once` exits with status `1`. The next run starts over.
- A failed download is counted as `failed_downloads` in the run summary and is retried on the next run. It does not change the exit status, the same as in album exports.
- If an exported file is deleted from the target, it is downloaded again to its recorded path on the next run.
- Assets that later leave the library (trashed, deleted, or moved to the locked folder) keep their exported files. The exporter never deletes anything.
- Immich pages by offset. If the library changes while a run is enumerating it, an asset can be missed in that run. It is picked up by the next run.

The run summary looks like this:

```text
[juliane.kluge] Sync finished: source=library imported=12 skipped=4810 conflicted=0 failed_downloads=0 not_owned=0 unverified_owner=0 failed_enumeration=0
```

### Album folders

Library exports can sort each file into a folder named after one of its albums, with a fallback folder for files in no album. The library stays the source of truth: every owned asset is exported exactly once, whether it is in no album, one album or several. Album membership only decides the folder.

```text
2026/
  Camera/
  Screenshots/
  WhatsApp Images/
  No Album/
```

```yaml
selection:
  source: library
  album_folders:
    enabled: true
    include_shared: false
    priority: [Camera, Screenshots]
    fallback: No Album
templates:
  # Default when album_folders is enabled and asset_folder is not set:
  # asset_folder: "{{ asset_date.strftime('%Y') }}/{{ album_folder }}"
  filename: "{{ original_stem }}{{ collision_suffix }}{{ ext }}"
```

| Setting | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Look up album memberships and provide `album_folder` to `templates.asset_folder`. Requires `selection.source: library`. |
| `include_shared` | `false` | Also use albums that other users own and share with this account. By default only the account's own albums count. Either way, only assets the account owns are exported. |
| `priority` | `[]` | Album names, matched case-insensitively, that win when an asset is in several eligible albums. Earlier entries win. |
| `fallback` | `No Album` | Folder for assets that are in no eligible album. |
| `layout` | `single` | `single`: each asset gets one folder, chosen by `priority`. `all_albums`: each asset gets an entry in every eligible album folder (see [Every album: `layout: all_albums`](#every-album-layout-all_albums)). |
| `link_fallback` | `none` | `all_albums` only. `copy` stores a separate copy when the filesystem cannot create a hard link. With `none`, the missing entry is reported and not created. |

`templates.asset_folder` must use `album_folder`, and `album_folder` may only be used with `album_folders.enabled: true`. The first folder is the capture year (`asset_date`), the same date that `templates.filename` uses.

How the folder is chosen:

1. The eligible albums are the account's own albums, plus shared albums with `include_shared: true`. Albums whose names match `behavior.ignored_album_patterns` (default `#*`) are never eligible.
2. An asset in no eligible album goes to `fallback`.
3. An asset in several eligible albums goes to the album that comes first in `priority`. If none of its albums is listed, or several have the same name, the alphabetically first name (case-insensitive) wins, then the lowest album ID. The same memberships always give the same folder.
4. The album name is sanitized into one folder name: characters that are invalid on Windows or Unix, including `/` and `\`, become spaces, and leading or trailing dots and spaces are removed. An album that is also named like `fallback` shares that folder.

The API key additionally needs `album.read`: `user.read`, `album.read`, `asset.read` and `asset.download`.

If any eligible album cannot be read completely (HTTP or network error, missing permission, inconsistent count), nothing is exported in that run, because any asset could belong to the failed album. The run summary shows `failed_enumeration=1`, `sync-once` exits with status `1`, and the next run tries again. An asset is put into `fallback` only after every eligible album was read successfully.

Once a file is exported, it stays at its recorded path. If an asset is added to another album later, or the priority list changes, the existing file does not move by itself. [`migrate-layout`](#moving-existing-exports-migrate-layout) moves it.

### Every album: `layout: all_albums`

With `layout: all_albums`, an asset in several albums appears in each of their folders. It is downloaded once; every further entry is a hard link to the same file, so it takes no extra disk space.

```text
2026/
  Camera/IMG_0001.jpg      # downloaded
  Holiday/IMG_0001.jpg     # hard link to the same file
  No Album/IMG_0002.jpg    # in no eligible album
```

```yaml
selection:
  source: library
  album_folders:
    enabled: true
    layout: all_albums
    link_fallback: none   # or: copy
```

- Every eligible album gets an entry. Assets in no eligible album get one entry in `fallback`. `priority` only decides which album folder receives the download; the others are linked to it.
- Albums whose names give the same folder share one file.
- Existing files are reused. If the asset already has an exported file in the target folder, for example from the `single` layout, that file becomes the entry. Otherwise a link is created from any existing copy, and the asset is downloaded only if no copy exists. Switching an existing profile from `single` to `all_albums` therefore downloads nothing again.
- A link never overwrites anything. If the name is taken, `collision_policy: append` adds a suffix (`IMG_0001_01.jpg`) and `skip` leaves the entry out. `collision_policy: overwrite` is not allowed with this layout.
- Every path of an asset is tracked. If one goes missing, the next sync recreates it at the same path from a surviving copy. If all copies are gone, the asset is downloaded once more and linked again.
- An interrupted sync leaves no duplicates. Each path is recorded before its file is created, and files are placed atomically, so the next sync takes over an entry that was created but not yet recorded.
- Any existing copy can be the link source. If one copy is on another filesystem, the next one is tried before the entry counts as `failed_links`.
- When album membership changes, existing paths are kept: an asset that leaves an album stays in that album's folder, and an asset that joins one is linked into the new folder. A renamed album keeps its existing entries at their old paths. New entries use the new name.
- Hard links require all album folders to be on one filesystem, and a filesystem that supports hard links (some SMB and FAT mounts do not). If a link cannot be created, the entry is left out, a warning names the problem, and the run summary counts it as `failed_links`. The name is reserved, so a later run creates the entry once links work. With `link_fallback: copy`, a separate copy is stored instead, which takes extra disk space.
- Each hard link is the same file, so editing one entry in place changes all of them. Deleting one entry deletes only that name.
- The run summary adds `linked`, `copied` and `failed_links`.
- `migrate-layout` skips profiles with this layout. Sync places files itself.

### Moving existing exports (`migrate-layout`)

When you change the layout of a library profile, for example by enabling album folders on a profile that so far exported into year folders, existing files stay where they are. New files use the new layout. To move the existing files as well, run `migrate-layout`. It moves files within the target directory and updates their tracked paths. Nothing is downloaded again.

1. Stop the worker (`./run.sh down`), so no sync runs during the migration.
2. Preview: `./run.sh migrate-layout`. This changes nothing. It logs every planned move, every collision, and a summary per user.
3. Apply: `./run.sh migrate-layout --apply`.
4. Start the worker again.

Add `--user NAME` (repeatable) to migrate only some users. Profiles that are not library exports are skipped.

```text
[juliane] Layout migration preview (nothing changed; rerun with --apply): would_move=4810 in_place=0 collisions=3 left_in_place=0 not_exported=2 would_resume=0 failed=0
```

- The migration reads the library and the album memberships the same way a sync does. If that fails, nothing is moved (unfinished moves from an earlier run are not resumed either) and the command exits with status `1`.
- Every exported file of an owned asset is moved to the folder the current templates produce for it. The file name stays the same. Files that are already in the right folder are counted as `in_place`. Files exported before by album exports of the same profile are moved too.
- Assets with no exported file are counted as `not_exported`. The next sync downloads them.
- Collisions: if the destination name is taken, the file gets a suffix (`IMG_0001_01.jpg`) under `collision_policy: append`. Under `skip` or `overwrite` it stays where it is and is counted as `left_in_place`. A migration never overwrites a file.
- Folders that become empty are removed. Files are never deleted.
- Every move is recorded in the state database before the file is touched. If the migration is interrupted, run it again: unfinished moves are completed first, without losing or duplicating files. A sync also completes unfinished moves before it downloads anything.
- All files must be on the same filesystem as `paths.target_root`, because files are moved, not copied. A move never replaces anything at the destination, not even a dangling symlink: it uses a hard link, or an atomic no-replace rename (`renameat2`) on filesystems without hard links. If the filesystem supports neither, the file stays where it is and is counted as `failed`.

### Identical originals under different asset IDs

The same photo can exist more than once in Immich under different asset IDs, for example once as a phone upload and once in an external (family) library, or once in your account and once in another family member's account. Library exports treat such assets as one photo (`behavior.deduplicate_identical_assets`, default `true`):

- Assets count as identical only if their original bytes have the same SHA-1. Matching names, dates or sizes alone never merge assets.
  - For uploads, Immich reports a SHA-1 of the file content. It is used directly, with no extra download.
  - External-library assets may only have a path-based checksum. Their bytes are hashed instead, but only when their file size matches another asset. The original is streamed from Immich without being saved. Exported files are not used for this, since they may hold an older version of a changed original. Results are cached in the state database and computed again only when Immich reports a change to the file (modification time, path, size or checksum).
- Candidates are the assets you own. With `album_folders.include_shared: true`, other users' assets in eligible albums count too. Without it, other users' assets are never used, not even when they are in an album you own. Groups without an asset you own are ignored.
- The bytes are stored once. Your own upload is preferred, then your oldest upload, before library copies and other users' copies. If Immich cannot serve the preferred copy, the next identical copy is downloaded instead.
- The album memberships of all copies are merged. With `layout: all_albums`, the photo gets an entry in every album of every copy, all hard links of one file. With `layout: single`, the merged albums decide its one folder. A folder that already holds a file of any copy gets no second one, so no `IMG_1234_01.jpg` appears for identical bytes.
- Existing files are never moved or removed. If earlier runs exported two identical copies, both stay. Use `duplicates-report` to find them.

#### Reporting existing duplicates (`duplicates-report`)

```bash
./run.sh duplicates-report --output /data/duplicates.csv   # or --user NAME
```

This only reads Immich, the state database (opened read-only, no hashes are cached) and the target. Profiles without a state database are skipped. It writes one CSV row per exported file of a duplicate group, and one per copy that has no exported file. Columns: `user`, `group_sha1`, `asset_id`, `preferred`, `owner` (`self` or `other:<id>`), `source` (`upload` or `external_library`), `checksum` (`immich` or `hashed`), `original_file_name`, `file`, `action`. Every exported file is hashed and compared with the group's SHA-1 before a removal is suggested. The `action` column suggests how to clean up each folder by hand:

- `keep`: the file to keep in its folder. The preferred copy's file wins, then the shortest name.
- `remove_copy`: a separate copy of the same bytes in the same folder, such as the `_01` file.
- `remove_link`: a second name in the same folder that is a hard link of the kept file. It takes no extra space.
- `modified`: the file's bytes differ from the original, for example because it was edited or replaced locally. It is never suggested for removal.
- `not_exported`: this copy has no exported file.

After you delete `remove_copy` and `remove_link` files, sync does not recreate them, because an identical file remains in that folder. Files of identical copies in different folders are not reported for removal: each album keeps its entry.

### Switching an existing profile to library exports

You can switch a profile that already exports albums to library exports without clearing its target directory or state database:

1. Add the `user.read` permission to the profile's API key, or create a new key with `user.read`, `asset.read` and `asset.download` in the same Immich account.
2. Set `selection.source: library` and a `templates.asset_folder` that uses no album variables. Keep `paths.target_root`, `paths.state_db_path` and the user `name` unchanged, because the export history is stored per name.
3. Run `sync-once` once with `behavior.dry_run: true` to check the selection, then once without it.

The exporter matches assets by their Immich asset ID across album and library exports. An asset that was already exported for any album stays at its existing path and is not downloaded again, even if the new `templates.asset_folder` would put it elsewhere. Only owned assets that were not exported before are downloaded, into the new layout. A second run without changes downloads nothing. Switching back to `albums` reuses the library exports the same way, as long as `behavior.deduplication_mode` is `global`.

Files from albums owned by other users stay in the target directory. Library exports do not track or remove them.

## poll

### `poll.interval_seconds`

Polling interval for worker mode.

- Required: no
- Type: integer
- Default: `600`

Used only by the long-running worker. It does not affect `sync-once` mode.

Set this to `null` when using `poll.cron`.

### `poll.cron`

Cron expression for worker mode scheduling.

- Required: no
- Type: string (cron expression)
- Default: empty

Examples:

- `*/10 * * * *` (every 10 minutes)
- `0 * * * *` (hourly)
- `0 2 * * *` (daily at 02:00)

Notes:

- Configure exactly one of `poll.interval_seconds` or `poll.cron`.
- Cron scheduling follows the container timezone (`TZ`).
- If a sync run takes longer than one cron window, missed windows are skipped and the next future run is used.

## paths

### `paths.target_root`

Root directory where exported albums are written.

- Required: no
- Type: filesystem path
- Default: `/target`

This should usually be a mounted Docker volume or bind mount.

### `paths.state_db_path`

SQLite database path used to track exported assets and frozen album-directory mappings.

- Required: no
- Type: filesystem path
- Default: `/data/importer.db`

This path should be persistent across restarts if you want idempotent sync behavior.

## templates

Templates use Jinja2.

Rendered paths are sanitized:

- unsafe Windows and Unix path characters are removed or replaced
- path traversal like `..` is rejected
- empty path segments collapse to `untitled`

### `templates.folder`

Template for the relative destination folder.

- Required: no
- Type: string
- Default: `{{ album_date.strftime('%Y') }}/{{ album_date.strftime('%Y-%m-%d') }} {{ album_display_title }}`

Available variables:

- `album`: full album object from Immich
- `album_date`: resolved album date used for folder layout
- `album_title`: raw album name
- `album_slug`: sanitized album name
- `album_display_title`: sanitized album name with a leading `YYYY-MM-DD ` prefix removed when it matches `album_date`

Default behavior example:

- album name: `2026-01-24 Winter Trip`
- folder result: `2026/2026-01-24 Winter Trip`

### `templates.asset_folder`

Optional template for the relative destination folder of each asset in the selected albums. When set, it takes precedence over `templates.folder` and bypasses the frozen album directory mapping. Omit it (or leave it empty) to use the existing album layout.

- Required: no
- Type: string
- Default: unset

Available variables:

- `asset`: full asset object from Immich
- `asset_date`: the same resolved asset timestamp as in `templates.filename`
- `album`, `album_date`, `album_title`, `album_slug`, `album_display_title`: the same album variables as in `templates.folder`

The template is rendered for every asset, and not every asset has every metadata field. If rendering fails for an asset, for example because it references a missing field like `asset.exifInfo.city`, that asset is skipped with a warning and recorded as `skipped_template_error`; the rest of the sync continues. Use a Jinja default to avoid gaps: `{{ asset.exifInfo.city | default('Unknown') }}`. The same applies to `templates.filename`.

To organize assets by capture year and use their original filenames with the exporter's normalized extensions, configure the following settings on the profile.

```yaml
templates:
  asset_folder: "{{ asset_date.strftime('%Y') }}"
  filename: "{{ original_stem }}{{ collision_suffix }}{{ ext }}"

behavior:
  collision_policy: append
  deduplication_mode: global
```

For example, one album can export to both `2023/IMG_0001.jpg` and `2024/IMG_0002.jpg`. With global deduplication, an asset appearing in multiple selected albums is exported once per profile. With `deduplication_mode: album`, the same asset in two albums lands in the same year folder twice (`IMG_0001.jpg` and `IMG_0001_01.jpg` under `append`), so prefer `global` for album-independent layouts.

To keep albums but group them by capture year, combine both kinds of variables:

```yaml
templates:
  asset_folder: "{{ asset_date.strftime('%Y') }}/{{ album_display_title }}"
```

Folders rendered this way follow album renames for newly exported assets, because the frozen album mapping is not used. When you enable this setting on an existing profile with deduplication enabled, previously exported files stay at their recorded paths. Use a new profile and an empty target directory to build a year-only tree from scratch.

### `templates.filename`

Template for the relative filename inside the destination folder.

- Required: no
- Type: string
- Default: `{{ asset_date.strftime('%Y%m%d_%H%M%S') }}{{ collision_suffix }}{{ ext }}`

Available variables:

- `asset`: full asset object from Immich
- `asset_date`: resolved asset timestamp used for naming and file timestamps
- `collision_suffix`: empty string normally, or `_01`, `_02`, and so on during collision handling
- `ext`: resolved lowercase file extension including the leading dot
- `original_filename`: original asset filename when available
- `original_stem`: original filename without extension

`asset_date` is resolved in the container timezone. If you rely on local wall-clock naming, set `TZ` in `.env` accordingly.

## behavior

### `behavior.collision_policy`

Controls what happens when the target filename already exists.

- Required: no
- Type: `append`, `skip`, or `overwrite`
- Default: `append`

Behavior:

- `append`: create `..._01`, `..._02`, and so on
- `skip`: do not export the colliding asset
- `overwrite`: replace the existing target file

### `behavior.freeze_album_directory`

Keep the first resolved album folder even if the album is later renamed in Immich.

- Required: no
- Type: boolean
- Default: `true`

This is what prevents album renames from reshuffling already-exported folders.

Applies to `templates.folder` only; it has no effect when `templates.asset_folder` is set.

### `behavior.preserve_file_timestamps`

Set the target file timestamps to the resolved asset timestamp.

- Required: no
- Type: boolean
- Default: `true`

### `behavior.deduplication_mode`

Controls how aggressively the exporter deduplicates by asset ID.

- Required: no
- Type: `global`, `album`, or `none`
- Default: `global`

Behavior:

- `global`: import an asset ID only once across all albums
- `album`: deduplicate only within the same album ID
- `none`: disable asset-ID deduplication checks

With `selection.source: library`, `global` and `album` behave the same way: each asset is exported once, and files already exported for any album are reused. `none` is not allowed there.

This setting compares asset IDs only. Different asset IDs with identical bytes are handled by `behavior.deduplicate_identical_assets`.

### `behavior.deduplicate_identical_assets`

Library exports only: export assets with identical original bytes once, under the merged album memberships of all copies. See [Identical originals under different asset IDs](#identical-originals-under-different-asset-ids).

- Required: no
- Type: boolean
- Default: `true`

Set it to `false` to export every asset ID separately, as before. It has no effect on album exports.

### `behavior.ignored_album_patterns`

Album-name patterns to skip before import.

- Required: no
- Type: list of strings (shell-style patterns)
- Default: `["#*"]`

Patterns are matched against album names using shell-style matching (for example `#*`, `Private*`, `*_tmp`).

By default, albums whose names start with `#` are ignored.

### `behavior.dry_run`

Resolve export actions without writing files.

- Required: no
- Type: boolean
- Default: `false`

Useful for validating selection and path templates before a real run.

## users

Optional. Exports albums or libraries for several Immich users from one container and one config file.

Without `users`, the file describes a single user exactly as shown above. With `users`, the top-level sections act as shared defaults, and each entry is deep-merged on top of them:

```yaml
immich:
  base_url: ${IMMICH_BASE_URL:http://immich-server:2283/api}

paths:
  target_root: /target
  state_db_path: /data/importer.db

poll:
  interval_seconds: 600

templates: ...
behavior: ...

users:
  - name: alice
    immich:
      api_key: ${IMMICH_API_KEY_ALICE}
  - name: bob
    immich:
      api_key: ${IMMICH_API_KEY_BOB}
    selection:
      mode: owned
    paths:
      target_root: /target/bob-archive
```

Rules:

- `name` is required, must be unique, and may contain only letters, digits, `.`, `_` and `-`. It labels log lines (`[alice] ...`) and scopes the import state.
- An entry may override `immich`, `selection`, `paths`, `templates` and `behavior`. Nested keys are merged and lists are replaced. Other keys, including `poll`, cause an error.
- `poll` is always taken from the top level. All users sync one after another on every scheduled run.
- `paths.target_root` defaults to `<top-level target_root>/<name>`, for example `/target/alice`. The target roots of two users must not be the same or nested inside each other.
- `paths.state_db_path` is shared by default. Each user's rows are stored separately in it.
- Every user gets a complete tree of their own. An album shared between two users is exported once for each of them, so those assets are stored twice on disk. Deduplication (`behavior.deduplication_mode`) applies only within one user.
- If one user fails (for example because of an invalid API key), the error is logged and the other users still run. `sync-once` exits with status `1` if any user failed.

Each user needs their own API key, created inside that user's Immich account, with the permissions listed under `immich.api_key`. Variables referenced as `${...}` must exist inside the container: add them to the service's `environment:` in your compose file (see the commented lines in `docker-compose.example.yml`), or write the keys into `config.yml` directly.

### Switching an existing setup to `users`

State recorded before multi-user support is stored under an internal `default` profile. A newly named user starts with no state and exports everything again into their own `target_root`. To keep an existing export tree without a re-export, name that user `default` and point it at the old target directory:

```yaml
paths:
  target_root: /target

users:
  - name: default
    immich: { api_key: ${IMMICH_API_KEY} }
    paths: { target_root: /target }
```

Because target roots may not overlap, the other users then need target roots outside `/target`, for example `/exports/bob`.

## Environment Variable Expansion

The configuration loader supports these forms:

- `${NAME}`
- `${NAME:default}`

Examples:

- `${IMMICH_API_KEY}`
- `${IMMICH_BASE_URL:http://immich-server:2283/api}`

Expansion is applied recursively to strings inside maps and lists.
