"""Scan repository text for accidental credentials without revealing matches."""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TextIO

Finding = tuple[str, int, str]

_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GROQ_KEY", re.compile(r"gsk_[A-Za-z0-9]{20,}")),
    ("GOOGLE_API_KEY", re.compile(r"AIza[A-Za-z0-9_-]{35}")),
    ("OPENAI_KEY", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}")),
    ("GITHUB_TOKEN", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}")),
    ("AWS_ACCESS_KEY_ID", re.compile(r"(?:AKIA|ASIA)[A-Z0-9]{16}")),
    (
        "PEM_PRIVATE_KEY",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"),
    ),
    (
        "BEARER_TOKEN",
        re.compile(r"Authorization\s*:\s*Bearer\s+[A-Za-z0-9._~+/-]{20,}=?", re.IGNORECASE),
    ),
    (
        "QUOTED_SECRET_ASSIGNMENT",
        re.compile(
            r"(?:[\"']?\w*(?:api[_-]?key|secret|token|password)\w*[\"']?)"
            r"\s*[:=]\s*[\"']([^\"']{20,})[\"']",
            re.IGNORECASE,
        ),
    ),
)
_ENV_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD", re.IGNORECASE)
_ENV_ASSIGNMENT = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
_SKIP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".hypothesis",
    ".cache",
}


def _is_env_file(name: str) -> bool:
    """Return whether a filename is an env file that should stay unscanned."""
    return name == ".env" or (name.startswith(".env.") and name != ".env.example")


def _gitignore_rules(root: Path) -> tuple[tuple[str, bool, bool], ...]:
    """Read simple root .gitignore patterns for scan exclusion only."""
    ignore_file = root / ".gitignore"
    try:
        lines = ignore_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ()
    rules: list[tuple[str, bool, bool]] = []
    for line in lines:
        pattern = line.strip()
        if not pattern or pattern.startswith("#"):
            continue
        negated = pattern.startswith("!")
        if negated:
            pattern = pattern[1:]
        directory_only = pattern.endswith("/")
        pattern = pattern.strip("/")
        if pattern:
            rules.append((pattern, negated, directory_only))
    return tuple(rules)


def _is_git_ignored(
    relative_path: Path, *, is_directory: bool, rules: tuple[tuple[str, bool, bool], ...]
) -> bool:
    parts = relative_path.parts
    candidates = [Path(*parts[:index]).as_posix() for index in range(1, len(parts) + 1)]
    ignored = False
    for pattern, negated, directory_only in rules:
        matched = False
        if directory_only:
            candidate_parts = candidates if is_directory else candidates[:-1]
        else:
            candidate_parts = candidates
        if "/" in pattern:
            matched = any(fnmatch.fnmatchcase(candidate, pattern) for candidate in candidate_parts)
        else:
            matched = any(
                fnmatch.fnmatchcase(Path(candidate).name, pattern) for candidate in candidate_parts
            )
        if matched:
            ignored = not negated
    return ignored


def _walk_files(root: Path) -> Iterable[Path]:
    """Yield scan-eligible files under root without opening excluded env files."""
    rules = _gitignore_rules(root)
    for current, directory_names, file_names in os.walk(root):
        current_path = Path(current)
        at_root = current_path == root
        directory_names[:] = sorted(
            name
            for name in directory_names
            if name not in _SKIP_DIRS
            and not (at_root and name == "state")
            and not _is_git_ignored(
                (current_path / name).relative_to(root), is_directory=True, rules=rules
            )
        )
        for file_name in sorted(file_names):
            path = current_path / file_name
            relative_path = path.relative_to(root)
            if _is_env_file(file_name):
                continue
            if not _is_git_ignored(relative_path, is_directory=False, rules=rules):
                yield path


def _ci_environment_files(root: Path) -> list[Finding]:
    """Find excluded env files for CI without opening their contents."""
    findings: list[Finding] = []
    for current, directory_names, file_names in os.walk(root):
        current_path = Path(current)
        at_root = current_path == root
        directory_names[:] = sorted(
            name
            for name in directory_names
            if name not in _SKIP_DIRS and not (at_root and name == "state")
        )
        for file_name in file_names:
            if _is_env_file(file_name):
                relative_path = (current_path / file_name).relative_to(root).as_posix()
                findings.append((relative_path, 1, "CI_ENV_FILE_PRESENT"))
    return findings


def _line_rules(line: str) -> set[str]:
    """Return rule identifiers matching a line, without returning matched text."""
    return {rule for rule, pattern in _RULES if pattern.search(line)}


def _scan_text(path: str, text: str) -> list[Finding]:
    findings: list[Finding] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        findings.extend((path, line_number, rule) for rule in sorted(_line_rules(line)))
    return findings


def scan_repository(root: Path, *, ci: bool | None = None) -> list[Finding]:
    """Scan eligible repository files, returning paths, line numbers, and rule names."""
    findings: list[Finding] = []
    root = root.resolve()
    use_ci_checks = os.environ.get("CI") == "true" if ci is None else ci
    if use_ci_checks:
        findings.extend(_ci_environment_files(root))
    for path in _walk_files(root):
        relative_path = path.relative_to(root).as_posix()
        if use_ci_checks and _is_env_file(path.name):
            findings.append((relative_path, 1, "CI_ENV_FILE_PRESENT"))
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        findings.extend(_scan_text(relative_path, text))
        if path.name == ".env.example":
            for line_number, line in enumerate(text.splitlines(), start=1):
                assignment = _ENV_ASSIGNMENT.match(line)
                if assignment and _ENV_SECRET_NAME.search(assignment.group(1)):
                    if assignment.group(2) != "":
                        findings.append(
                            (relative_path, line_number, "ENV_EXAMPLE_SECRET_NOT_EMPTY")
                        )
    if use_ci_checks and (root / "state").is_dir():
        findings.append(("state/", 1, "CI_STATE_DIRECTORY_PRESENT"))
    return sorted(set(findings))


def _added_lines(stdin_text: str) -> str:
    """Keep only added diff lines, excluding the file header."""
    return "\n".join(
        line[1:]
        for line in stdin_text.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )


def _emit_findings(findings: Iterable[Finding], output: TextIO) -> int:
    materialized = list(findings)
    for path, line_number, rule in materialized:
        print(f"{path}:{line_number}: {rule}", file=output)
    return 1 if materialized else 0


def run_scan(root: Path, output: TextIO, *, ci: bool | None = None) -> int:
    """Run a repository scan and write only finding locations and rule names."""
    return _emit_findings(scan_repository(root, ci=ci), output)


def main(argv: Sequence[str] | None = None) -> int:
    """Scan the repository or added lines from standard input."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stdin", action="store_true", help="scan added lines from standard input")
    arguments = parser.parse_args(argv)
    if arguments.stdin:
        text = _added_lines(sys.stdin.read())
        return _emit_findings(_scan_text("<stdin>", text), sys.stdout)
    root = Path(__file__).resolve().parents[1]
    return run_scan(root, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main())
