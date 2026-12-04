from __future__ import annotations

from pathlib import Path

import pytest

from immich_album_exporter.config import load_configs

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"
EXAMPLE_FILES = sorted(EXAMPLES_DIR.glob("*.yml"))


def test_examples_directory_is_not_empty() -> None:
    assert EXAMPLE_FILES


@pytest.mark.parametrize("path", EXAMPLE_FILES, ids=lambda p: p.name)
def test_example_config_loads(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMMICH_API_KEY", "example-key")
    monkeypatch.setenv("IMMICH_BOB_API_KEY", "example-key-bob")

    configs = load_configs(path)

    assert configs
