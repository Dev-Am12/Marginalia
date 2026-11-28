"""Verify that installed distributions match the repository's exact pins."""

from __future__ import annotations

import importlib.metadata
import re
from pathlib import Path

_BANNED_DISTRIBUTIONS = {
    "pillow",
    "pymupdf",
    "torch",
    "tensorflow",
    "transformers",
    "sentence-transformers",
    "langchain",
    "langchain-core",
    "langchain-community",
    "langgraph",
    "docker",
    "ollama",
    "reportlab",
}


def _normalized_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def test_all_requirement_pins_are_installed_exactly() -> None:
    repository_root = Path(__file__).resolve().parents[1]
    pins: dict[str, str] = {}
    requirements_files = (
        repository_root / "requirements.txt",
        repository_root / "requirements-dev.txt",
    )
    for requirements_file in requirements_files:
        for raw_line in requirements_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith("-r "):
                continue
            name, version = line.split("==", maxsplit=1)
            pins[_normalized_name(name)] = version
    assert pins
    for name, expected_version in pins.items():
        assert importlib.metadata.version(name) == expected_version


def test_no_banned_distribution_is_installed() -> None:
    installed_names = {
        _normalized_name(distribution.metadata["Name"])
        for distribution in importlib.metadata.distributions()
        if distribution.metadata["Name"]
    }
    assert not installed_names & _BANNED_DISTRIBUTIONS
