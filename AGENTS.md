# Agent Instructions

These rules are binding for all coding agents (Claude Code, GitHub Copilot, Codex, Cursor, and others) working in this repository.

## Related documents

- [README.md](README.md): overview, setup, CI, image tags and the release process
- [docs/CONFIGURATION.MD](docs/CONFIGURATION.MD): full configuration reference
- [CHANGELOG.md](CHANGELOG.md): change history (see the rules below)
- [run.sh](run.sh): entry point for all development and test commands
- [.github/workflows/ci.yml](.github/workflows/ci.yml): CI pipeline
- [.github/skills/](.github/skills/): agent skills (e.g. `ssh` for remote diagnostics)

## Development workflow

- Use Docker-only workflows for this repository.
- Never create a Python virtual environment on the host.
- Never run `pip install`, `python -m venv`, `pytest`, or other Python tooling directly on the host system.
- Use [run.sh](run.sh) for all common operations. Prefer these commands:
  - `./run.sh up`
  - `./run.sh down`
  - `./run.sh sync`
  - `./run.sh unit-test`
  - `./run.sh test`
  - `./run.sh dev-shell`
- If a new development or test workflow is needed, add it to [run.sh](run.sh) rather than documenting a host-level command.
- When editing or validating code, assume the repository is mounted into the dev container via Docker Compose.
- Keep source code editable from the host, but execute Python inside containers only.

## Changelog

- For every user-facing change (feature, fix, behavior or config change), add exactly one line to the `## Unreleased` section of [CHANGELOG.md](CHANGELOG.md), newest first, in the form `- YYYY-MM-DD: Short description.`
- One line per change: no sub-bullets, no paragraphs.
- Skip pure refactors, test-only, and CI-only changes.
- When releasing, rename `## Unreleased` to `## X.Y.Z (YYYY-MM-DD)` and add a fresh empty `## Unreleased` section above it.

## Commits

- After completing code changes, propose a concise git commit message in the final response.
- Do not create commits automatically unless the user explicitly asks for a commit.
