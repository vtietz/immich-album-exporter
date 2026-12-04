from __future__ import annotations

import argparse
import logging
import sys

from .config import AppConfig, load_configs
from .duplicates_report import duplicates_report, write_header
from .exporter import build_exporter, build_runner
from .migration import migrate_layout


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="immich-album-exporter")
    parser.add_argument("command", choices=["sync-once", "worker", "migrate-layout", "duplicates-report"])
    parser.add_argument("--config", default="/config/config.yml")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="migrate-layout: move the files. Without it, only preview the moves and collisions.",
    )
    parser.add_argument(
        "--user",
        action="append",
        default=[],
        help="migrate-layout, duplicates-report: limit to this user name (repeatable). Default: all users.",
    )
    parser.add_argument(
        "--output",
        help="duplicates-report: write the CSV to this file instead of standard output.",
    )
    args = parser.parse_args(argv)

    configure_logging()
    if args.output and args.command != "duplicates-report":
        parser.error("--output is only valid with duplicates-report")
    if args.apply and args.command != "migrate-layout":
        parser.error("--apply is only valid with migrate-layout")
    if args.user and args.command not in {"migrate-layout", "duplicates-report"}:
        parser.error("--user is only valid with migrate-layout and duplicates-report")
    configs = load_configs(args.config)
    if args.command == "migrate-layout":
        return _migrate_layout(configs, apply=args.apply, users=args.user)
    if args.command == "duplicates-report":
        return _duplicates_report(configs, users=args.user, output=args.output)
    runner = build_runner(configs)

    try:
        if args.command == "sync-once":
            if not runner.run_once():
                # Album enumeration failures must not look like a successful (empty) run.
                return 1
        else:
            runner.run_forever()
    finally:
        runner.close()

    return 0


def _check_users(configs: list[AppConfig], users: list[str]) -> None:
    unknown = sorted(set(users) - {config.name for config in configs})
    if unknown:
        raise SystemExit(f"Unknown user(s): {', '.join(unknown)}")


def _duplicates_report(configs: list[AppConfig], *, users: list[str], output: str | None) -> int:
    _check_users(configs, users)
    handle = open(output, "w", newline="", encoding="utf-8") if output else sys.stdout
    succeeded = True
    try:
        write_header(handle)
        for config in configs:
            if users and config.name not in users:
                continue
            if not config.paths.state_db_path.is_file():
                logging.getLogger(__name__).info(
                    "Skipping duplicates report for %s: no state database at %s yet",
                    config.name or "the profile", config.paths.state_db_path,
                )
                continue
            exporter, client, state = build_exporter(config, read_only_state=True)
            try:
                result = duplicates_report(exporter, state, handle)
            finally:
                state.close()
                client.close()
            succeeded = succeeded and not result.failed
    finally:
        if output:
            handle.close()
    return 0 if succeeded else 1


def _migrate_layout(configs: list[AppConfig], *, apply: bool, users: list[str]) -> int:
    _check_users(configs, users)

    succeeded = True
    for config in configs:
        if users and config.name not in users:
            continue
        exporter, client, state = build_exporter(config)
        try:
            succeeded = migrate_layout(exporter, state, apply=apply).succeeded and succeeded
        finally:
            state.close()
            client.close()
    return 0 if succeeded else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
