# Immich Album Exporter

Backs up photos and videos from Immich into a plain folder structure on your own disk: either a user's complete library or selected albums. Files are the original downloads with their capture timestamps, named and sorted by templates you control. Nothing in Immich is changed, and nothing in the target is ever deleted.

Use it to keep an independent, browsable copy of your Immich library on a NAS, an external drive or any folder that your regular backup tool picks up.

## Two Ways to Export

| | Library backup | Album export |
| --- | --- | --- |
| Config | `selection.source: library` | `selection.source: albums` (default) |
| What | every photo and video the account owns, including assets in no album | albums owned by or shared with the account, optionally filtered |
| Layout | by capture date, e.g. `2026/`, or by album with [album folders](docs/CONFIGURATION.MD#album-folders): `2026/Camera/`, `2026/No Album/` | one folder per album, e.g. `2026/2026-01-24 Winter Trip/` |
| Each asset | exported once, even if it is in several albums (optionally hard-linked into every album folder) | exported per album (configurable with `deduplication_mode`) |
| Details | [Library exports](docs/CONFIGURATION.MD#library-exports) | [selection](docs/CONFIGURATION.MD#selection) |

Both modes can run side by side for several Immich users from one container, each with their own API key and target folder (see [users](docs/CONFIGURATION.MD#users)).

### What a library backup includes

- Included: timeline and archived photos and videos owned by the account, also from external libraries.
- Not included: partner assets and other users' assets in shared albums (they belong to another account and are backed up with that account's key), trashed assets, locked-folder assets, and the motion video part of Live Photos.
- Only the media files are exported. Immich metadata such as descriptions, faces, tags and favorites is not written to the target. Folder names can use album names and EXIF fields through templates.

See [What is exported](docs/CONFIGURATION.MD#what-is-exported) for the full list.

## Features

- Runs as a worker on a fixed interval or a cron schedule, or once with `sync-once`.
- Incremental: tracks every exported asset in SQLite and downloads only what is new. Files deleted from the target are downloaded again.
- Folder and filename templates (Jinja2) with album, date and EXIF variables.
- Preserves file timestamps based on Immich metadata.
- Never overwrites by default. Collisions can be configured to append, skip, or overwrite.
- Never deletes assets in Immich or files in the target, also not when assets are removed from Immich.
- Album exports: select owned and/or shared albums, include or exclude album IDs, ignore albums by name pattern (default `#*`) or by creation date. The first album folder is frozen so later renames in Immich do not reshuffle existing folders.
- Library backups: `migrate-layout` moves existing files into a new layout, for example after enabling album folders, without downloading them again.
- Library backups: identical originals under different asset IDs (for example an upload and its external-library copy) are stored once and placed in the albums of every copy. `duplicates-report` lists earlier duplicate files for local cleanup.

## Immich Compatibility

Tested against Immich `v3.3.5` and `v2.7.5` in CI (see `./run.sh test` below), and additionally verified with `v3.1.0`.

- Immich v3 no longer embeds the asset list in `GET /api/albums/{id}`. The exporter enumerates album assets page by page through `POST /api/search/metadata` and checks the result against the album's `assetCount`. Older servers that still embed assets keep using the embedded list.
- The enumerated set matches the previous behaviour exactly: timeline and archived assets, not trashed, not hidden (live-photo video parts), and not locked. Stacked assets are included.
- If an album cannot be enumerated completely (missing permission, HTTP or network error, malformed response, pagination problem, or a count that stays inconsistent after 3 attempts because the album keeps changing), that album is reported as failed, nothing is written for it, and the other albums continue. `sync-once` then exits with status `1`. The worker logs the error and retries on its next scheduled run.

## Default Layout

### Library backup

A library backup has no default folder template: set `templates.asset_folder`. A typical setup sorts by capture year and keeps the original file names:

```yaml
selection:
  source: library
templates:
  asset_folder: "{{ asset_date.strftime('%Y') }}"
  filename: "{{ original_stem }}{{ collision_suffix }}{{ ext }}"
```

```text
2026/
  IMG_0001.jpg
  PXL_20260124_091504.mp4
```

With [album folders](docs/CONFIGURATION.MD#album-folders) enabled, the default becomes `YEAR/<album>/`, with a `No Album` folder for assets in no album.

### Album export

The default folder template is:

```text
{{ album_date.strftime('%Y') }}/{{ album_date.strftime('%Y-%m-%d') }} {{ album_display_title }}
```

The default filename template is:

```text
{{ asset_date.strftime('%Y%m%d_%H%M%S') }}{{ collision_suffix }}{{ ext }}
```

With an album called `2026-01-24 Winter Trip`, the result will look like this:

```text
2026/
  2026-01-24 Winter Trip/
    20260124_091504.jpg
    20260124_091504_01.jpg
```

The layout is safe across Windows and Unix path rules.

## Configuration

Copy [config/config.example.yml](config/config.example.yml) to `config/config.yml` and adjust it.

If the defaults in the example config are fine for you, you can keep `config/config.yml` unchanged and set only the `IMMICH_*` values in `.env`. The compose files pass those variables into the container and the exporter resolves them from the config template at runtime.

For a field-by-field explanation of every config parameter, see [docs/CONFIGURATION.MD](docs/CONFIGURATION.MD).

For a complete real-world setup, see [examples/family-albums-and-library-backups.yml](examples/family-albums-and-library-backups.yml): one shared album export plus a full library backup for each of two people, with every album as a folder (hard-linked, so no extra disk space) and catch-all folders split by year.

```yaml
immich:
  base_url: ${IMMICH_BASE_URL:http://immich-server:2283/api}
  api_key: ${IMMICH_API_KEY:}
  access_token: ${IMMICH_ACCESS_TOKEN:}

selection:
  mode: owned_or_shared
  user_id: ${IMMICH_SELECTION_USER_ID:}
  start_date: ${IMMICH_SELECTION_START_DATE:}

poll:
  interval_seconds: 600
  # Set interval_seconds: null and use cron for calendar-based schedules.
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
```

Notes:

- Use either `api_key` or `access_token`.
- `user_id` is optional. If omitted, the exporter works with whatever the authenticated account can see.
- `start_date` is optional. If set, only albums with `createdAt` on or after that timestamp are exported. Use `YYYY-MM-DD` or a full ISO timestamp like `2026-01-01T00:00:00Z`.
- Polling supports either fixed seconds (`poll.interval_seconds`) or cron syntax (`poll.cron`). Configure exactly one.
- Folder and filename templates use Jinja2.
- To group assets from selected albums by capture year, set the optional `templates.asset_folder` on the profile. [Configuration guide](docs/CONFIGURATION.MD#templatesasset_folder)
- Timestamp-based filenames and preserved file timestamps follow the container timezone (`TZ`). Set `TZ` to your local zone (for example `Europe/Berlin`) to avoid hour offsets and unintended filename collisions.
- `deduplication_mode` controls asset-ID dedupe scope: `global` (across all albums), `album` (within one album only), or `none` (disabled).
- `ignored_album_patterns` is a list of shell-style patterns for album names to skip. Default is `[#*]`, which skips albums starting with `#`.
- To export for several Immich users, add a `users:` list. Each entry overrides the top-level settings (at least its own `immich.api_key`) and writes to `<target_root>/<name>` by default. See [docs/CONFIGURATION.MD](docs/CONFIGURATION.MD#users).

### Create an Immich API Key

Immich API keys are user-scoped, not global. A key belongs to the user account that created it, and the exporter can only see albums and assets that this user is allowed to access. The selected permissions further limit what that key can do.

For this exporter, the safest setup is usually a dedicated Immich user with albums shared to that user, then an API key created inside that same user account.

Create the key in the Immich web UI:

1. Sign in as the Immich user that should be used by the exporter.
2. Open `User Settings`.
3. Open `API Keys`.
4. Create a new key.
5. Give it a name such as `immich-album-exporter`.
6. Select only the permissions the exporter needs.
7. Copy the secret immediately and store it as `IMMICH_API_KEY` in `.env` or directly in `config/config.yml`.

Required permissions for this project:

- `album.read` — list albums and read album details
- `asset.read` — enumerate the assets of an album (`POST /api/search/metadata`); required since Immich v3, which no longer embeds assets in album responses
- `asset.download` — download original files

For library exports (`selection.source: library`), the key needs `user.read` instead of `album.read`, so that the exporter can check that every asset is owned by the key's account: `user.read`, `asset.read` and `asset.download`. With album folders (`selection.album_folders`), it needs `album.read` as well.

Upgrading from an earlier release: an existing key with only `album.read` and `asset.download` must additionally be granted `asset.read` when the server runs Immich v3. Without it every populated album is reported as failed (`HTTP 403 ... asset.read`) and nothing is exported; it is never treated as an empty album.

Not required for this exporter:

- `asset.upload`
- `album.update`
- `album.delete`
- any `admin*` permission
- `apiKey.*` permissions for runtime use

If you prefer not to manage fine-grained scopes at first, Immich also allows creating a broader key, but this project works with the three permissions above because it only lists albums, reads album details and asset metadata, and downloads original assets. It never needs write, delete, or admin permissions.

## Docker Usage

This repository is Docker-only for development and testing. Do not create a host virtualenv and do not install Python dependencies on the host. Use only [run.sh](run.sh).

Two compose variants are provided:

- [docker-compose.yml](docker-compose.yml): local development and local image builds
- [docker-compose.prod.yml](docker-compose.prod.yml): override used by `./run.sh prod-up` to switch from a locally built image to the published package image
- [docker-compose.example.yml](docker-compose.example.yml): standalone example for users who just want to run the published package directly

Prepare folders and config:

```bash
cp .env.example .env
cp config/config.example.yml config/config.yml
```

Then start the worker:

```bash
./run.sh up
```

Run a one-shot sync:

```bash
./run.sh sync
```

Run unit tests inside the dev container:

```bash
./run.sh unit-test
```

Open a shell in the dev container with the current project mounted:

```bash
./run.sh dev-shell
```

## Direct Script Execution

Docker remains the primary and tested workflow for this project.

You can run the entrypoint directly either inside Docker (recommended) or from a local Python environment (advanced/optional).

### Inside Docker (Recommended)

Run the module entrypoint directly:

```bash
docker compose run --rm --entrypoint python immich-album-exporter-dev -m immich_album_exporter sync-once --config /config/config.yml
```

Run the installed console script directly:

```bash
docker compose run --rm --entrypoint immich-album-exporter immich-album-exporter-dev sync-once --config /config/config.yml
```

Check available commands/options:

```bash
docker compose run --rm --entrypoint python immich-album-exporter-dev -m immich_album_exporter --help
docker compose run --rm --entrypoint immich-album-exporter immich-album-exporter-dev --help
```

### Local Python (Optional)

If you prefer a direct local run, create your own environment and install dependencies from [requirements.txt](requirements.txt):

Python 3.12 or newer is required.

`requirements.txt` and `requirements-dev.txt` are also used by the Docker build. They delegate to the package metadata in `pyproject.toml` (`.` and `.[dev]`), so dependency versions stay in a single source of truth.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Then run from source via the helper script:

```bash
./scripts/run-local.sh sync-once --config ./config/config.yml
```

Or call the module directly with `PYTHONPATH` set:

```bash
PYTHONPATH=./src python -m immich_album_exporter sync-once --config ./config/config.yml
```

Check available commands/options locally:

```bash
./scripts/run-local.sh --help
```

Stop the stack:

```bash
./run.sh down
```

If you want to run the published package without using `run.sh`, you can use the standalone example directly:

```bash
cp .env.example .env
cp config/config.example.yml config/config.yml
docker compose -f docker-compose.example.yml up -d
```

For the standalone example, you can keep the default local folders or point the bind mounts somewhere else in `.env` with:

- `IMMICH_EXPORTER_CONFIG_DIR`
- `IMMICH_EXPORTER_DATA_DIR`
- `IMMICH_EXPORTER_TARGET_DIR`

Use `PUID` and `PGID` in `.env` so written files match the host user permissions.

## Testing

### Unit tests

```bash
./run.sh unit-test
```

### Unit tests against the runtime image

```bash
./run.sh image-test
```

Builds the production (`runtime`) image and runs the unit suite against the package installed in it (no source mount), so the shipped module itself is tested.

### End-to-end test with a real Immich server

```bash
./run.sh test                         # Immich v3.3.5 (default)
IMMICH_VERSION=v2.7.5 ./run.sh test   # legacy API generation
```

The test wrapper downloads the official Immich Docker Compose file for `IMMICH_VERSION` into `.tmp/e2e/immich` and boots it. It then seeds users and generated image and video assets through the Immich API and runs the installed exporter against that server. It verifies that:

- after an album rename and a newly uploaded video, the original target folder mapping stays frozen;
- a shared album with 1,001 assets is exported completely with an API key limited to `album.read`, `asset.read` and `asset.download`, and a second run imports nothing;
- on Immich v3, a key without `asset.read` makes the run fail instead of reporting an empty album;
- `owned` mode does not pick up albums that are only shared with the user.

## GitHub Container Build

A single workflow, [.github/workflows/ci.yml](.github/workflows/ci.yml) (`CI`), runs three jobs:

- **Unit tests**: on every push and pull request, in the dev container and against the runtime image
- **E2E**: real Immich end-to-end tests against v3.3.5 and v2.7.5, on pushes, manual runs and a weekly schedule
- **Publish image**: pushes the image to GitHub Container Registry after the tests pass on a push

The package is published to `ghcr.io/vtietz/immich-album-exporter` with these tags:

- `latest`: the current `main` branch
- `0.6.0` / `v0.6.0`: an exact [release](https://github.com/vtietz/immich-album-exporter/releases)
- `0.6`: the latest patch release of that minor version

For unattended setups, pin a release instead of `latest` by setting `IMMICH_ALBUM_EXPORTER_IMAGE=ghcr.io/vtietz/immich-album-exporter:0.6` in `.env`. Check the release notes before upgrading.

### Creating a release

1. Bump `__version__` in [src/immich_album_exporter/__init__.py](src/immich_album_exporter/__init__.py), rename `## Unreleased` in [CHANGELOG.md](CHANGELOG.md) to `## X.Y.Z (YYYY-MM-DD)`, and push to `main`.
2. Run `gh release create vX.Y.Z --title vX.Y.Z --notes "..."` (or `--generate-notes`). The tag triggers CI, which publishes the versioned image after the tests pass.

