from __future__ import annotations

import argparse
import logging
import sys

from .config import AppConfig, load_configs
from .exporter import build_exporter, build_runner
from .migration import migrate_layout


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="immich-album-exporter")
    parser.add_argument("command", choices=["sync-once", "worker", "migrate-layout"])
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
        help="migrate-layout: limit to this user name (repeatable). Default: all users.",
    )
    args = parser.parse_args(argv)

    configure_logging()
    configs = load_configs(args.config)
    if args.command == "migrate-layout":
        return _migrate_layout(configs, apply=args.apply, users=args.user)
    if args.apply or args.user:
        parser.error("--apply and --user are only valid with migrate-layout")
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


def _migrate_layout(configs: list[AppConfig], *, apply: bool, users: list[str]) -> int:
    known = {config.name for config in configs}
    unknown = sorted(set(users) - known)
    if unknown:
        raise SystemExit(f"Unknown user(s): {', '.join(unknown)}")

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
