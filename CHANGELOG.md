# Changelog

One line per change: `- YYYY-MM-DD: description`. Newest first.

## Unreleased

## 0.8.0 (2026-12-04)

- 2026-12-04: Add `duplicates-report` command: a read-only CSV of identical originals and their exported files, for local cleanup.
- 2026-12-04: Library exports store identical originals under different asset IDs (compared by content SHA-1) once and merge their album memberships (`behavior.deduplicate_identical_assets`, default on).
- 2026-12-04: Add an annotated example config for a shared album export plus per-person library backups in `examples/`.

## 0.7.0 (2026-12-04)

- 2026-12-04: Downloads never replace a file or dangling symlink that appears at the destination, also not in a race.
- 2026-12-04: Add `selection.album_folders.layout: all_albums` to hard-link each library asset into every eligible album folder, downloading it only once.

## 0.6.0 (2026-12-04)

- 2026-12-04: Add `migrate-layout` command to move existing library exports into a new layout without re-downloading.
- 2026-12-04: Add album folders for library exports (`selection.album_folders`): sort files into `YEAR/<album>/` with a `No Album` fallback.

## 0.5.0 (2026-12-03)

- 2026-12-03: Add per-profile library export (`selection.source: library`).

## 0.4.0 (2026-11-25)

- 2026-11-25: Harden per-asset export folders.
- 2026-11-24: Add opt-in per-asset export folders.

## 0.3.0 (2026-11-23)

- 2026-11-23: Add multi-user exports.

## 0.2.0 (2026-11-04)

- 2026-11-04: Publish semver image tags (`X.Y.Z`, `X.Y`) to GHCR.
- 2026-11-04: Run E2E tests against Immich v3.3.5 and consolidate CI into a single workflow.
- 2026-11-04: Enumerate album assets via the search API for Immich v3 compatibility.
- 2026-05-16: Add `ignored_album_patterns` and skip albums matching `#*` by default.
- 2026-05-09: Add cron scheduling support for polling.
- 2026-05-04: Skip assets marked as deleted or trashed.
- 2026-05-04: Handle per-asset download HTTP errors without aborting the sync.
- 2026-05-04: Introduce `deduplication_mode` (`global`/`album`/`none`) and remove the legacy dedupe flag.
- 2026-04-13: Split Dockerfile stages and add requirements files.
- 2026-04-13: Fix local timezone handling in filename timestamps.
- 2026-04-13: Extend configuration options and documentation.
- 2026-04-13: Add start date filter for album exports.
- 2026-04-12: Run tests and publish the GHCR image on push.
- 2026-04-12: Add video support.

## 0.1.0 (2026-04-12)

- 2026-04-12: Initial album exporter.
