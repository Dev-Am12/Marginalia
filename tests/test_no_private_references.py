"""Guard test ensuring public repository files never reference private planning artifacts."""

from __future__ import annotations

import os
import re
from pathlib import Path

_SUFFIXES = frozenset({".md", ".py", ".toml", ".yml", ".yaml", ".txt", ".cfg", ".ini"})
_EXACT_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "staging",
        "blobs",
        "demo-output",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
    }
)


def _should_skip_dir(dir_name: str, rel_dir: Path) -> bool:
    if dir_name in _EXACT_SKIP_DIRS:
        return True
    if dir_name.startswith("state") or dir_name.endswith("-ws") or dir_name.endswith(".egg-info"):
        return True
    if rel_dir.as_posix() == "fixtures/official_trap_pack":
        return True
    return False


def _forbidden_patterns() -> list[tuple[str, re.Pattern[str]]]:
    plain_tokens = (
        "AGENTS" + ".md",
        "CONVENTIONS" + ".md",
        "PLAN" + ".md",
        "CONTEXT_" + "PACK",
        "KICKOFF_" + "RUNBOOK",
        "DELIVERABLES_" + "PLAN",
        "DEMO_" + "SCRIPT",
        "Marginalia-" + "docs",
        "trap-pack-" + "private",
    )
    patterns: list[tuple[str, re.Pattern[str]]] = [
        (token, re.compile(re.escape(token))) for token in plain_tokens
    ]
    log_token = "LOG" + ".md"
    patterns.append(
        (
            log_token,
            re.compile(r"(?<![A-Za-z0-9_])" + re.escape(log_token) + r"(?![A-Za-z0-9_])"),
        )
    )
    return patterns


def test_no_private_planning_references_in_repo() -> None:
    """No tracked/text file in the public tree names private guardrail or planning files."""
    repo_root = Path(__file__).resolve().parents[1]
    root_skip_files = {
        (repo_root / ("AGENTS" + ".md")).resolve(),
        (repo_root / ("CONVENTIONS" + ".md")).resolve(),
    }
    patterns = _forbidden_patterns()
    offenses: list[str] = []

    for current_root, dir_names, file_names in os.walk(repo_root):
        current_path = Path(current_root)
        kept_dirs: list[str] = []
        for dir_name in sorted(dir_names):
            rel_dir = (current_path / dir_name).relative_to(repo_root)
            if not _should_skip_dir(dir_name, rel_dir):
                kept_dirs.append(dir_name)
        dir_names[:] = kept_dirs

        for file_name in sorted(file_names):
            file_path = current_path / file_name
            if file_path.suffix.lower() not in _SUFFIXES:
                continue
            if file_path.resolve() in root_skip_files:
                continue
            text = file_path.read_text(encoding="utf-8", errors="replace")
            rel_file = file_path.relative_to(repo_root).as_posix()
            for line_no, line in enumerate(text.splitlines(), start=1):
                for label, pattern in patterns:
                    if pattern.search(line):
                        offenses.append(f"{rel_file}:{line_no} ({label})")

    assert not offenses, "Forbidden private planning references found:\n" + "\n".join(offenses)
