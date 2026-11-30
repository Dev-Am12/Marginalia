"""Tests tying documentation safety claims and metrics to codebase symbols and result files."""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")
_CODE_SPAN_RE = re.compile(r"`([^`]+)`")
_CLEAN_HALTS_RE = re.compile(r"^clean halts:\s*(\d+/\d+)\s*$", re.MULTILINE)


def _python_definitions(path: Path) -> set[str]:
    """Return top-level and class-qualified function/class names defined in a Python module."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
        elif isinstance(node, ast.ClassDef):
            names.add(node.name)
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names.add(f"{node.name}.{child.name}")
    return names


def _parse_scorecard_rows(safety_text: str) -> list[tuple[str, str, str, str]]:
    """Parse rows of the Scorecard Markdown table in ``SAFETY.md``."""
    rows: list[tuple[str, str, str, str]] = []
    in_table = False
    for raw_line in safety_text.splitlines():
        line = raw_line.strip()
        if line == "| Claim | Enforced where | Proven by | Evidence file |":
            in_table = True
            continue
        if not in_table:
            continue
        if line.startswith("| ---"):
            continue
        if not line.startswith("|"):
            break
        parts = [cell.strip() for cell in line.strip("|").split("|")]
        if len(parts) != 4:
            raise AssertionError(f"unexpected scorecard column count: {line!r}")
        rows.append((parts[0], parts[1], parts[2], parts[3]))
    assert rows, "SAFETY.md scorecard table produced zero rows"
    return rows


def _strip_fenced_blocks_and_future_section(text: str) -> str:
    """Remove fenced code blocks and anything under 'Added after this commit by the author'."""
    cutoff = text.find("## Added after this commit by the author")
    if cutoff != -1:
        text = text[:cutoff]
    lines: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            lines.append(line)
    return "\n".join(lines)


def test_safety_scorecard_symbols_and_tests_exist() -> None:
    """Every SAFETY.md scorecard row resolves to existing source symbols and test functions."""
    safety_text = (REPO_ROOT / "SAFETY.md").read_text(encoding="utf-8")
    rows = _parse_scorecard_rows(safety_text)

    all_test_funcs: set[str] = set()
    for test_file in sorted((REPO_ROOT / "tests").rglob("test_*.py")):
        all_test_funcs.update(_python_definitions(test_file))

    defs_cache: dict[Path, set[str]] = {}
    for claim, enforced_col, proven_col, evidence_col in rows:
        enforced_links = _LINK_RE.findall(enforced_col)
        enforced_symbols = _CODE_SPAN_RE.findall(enforced_col)
        assert enforced_links, f"missing source link in row {claim!r}"
        assert enforced_symbols, f"missing source symbol in row {claim!r}"

        src_rel = enforced_links[0].split("#", 1)[0]
        src_path = (REPO_ROOT / src_rel).resolve()
        assert src_path.is_file(), f"missing source file {src_rel!r} for {claim!r}"
        if src_path not in defs_cache:
            defs_cache[src_path] = _python_definitions(src_path)
        assert enforced_symbols[0] in defs_cache[src_path], (
            f"symbol {enforced_symbols[0]!r} not found in {src_rel!r} for {claim!r}"
        )

        proven_symbols = _CODE_SPAN_RE.findall(proven_col)
        assert proven_symbols, f"missing test function name in row {claim!r}"
        test_name = proven_symbols[0]

        evidence_links = _LINK_RE.findall(evidence_col)
        assert evidence_links, f"missing evidence link in row {claim!r}"
        ev_rel = evidence_links[0].split("#", 1)[0]
        ev_path = (REPO_ROOT / ev_rel).resolve()
        assert ev_path.is_file(), f"missing evidence file {ev_rel!r} for {claim!r}"

        if ev_path.suffix == ".py":
            if ev_path not in defs_cache:
                defs_cache[ev_path] = _python_definitions(ev_path)
            assert test_name in defs_cache[ev_path], (
                f"test {test_name!r} not found in {ev_rel!r} for {claim!r}"
            )
        else:
            assert test_name in all_test_funcs, (
                f"test {test_name!r} not found under tests/ for {claim!r}"
            )


def test_readme_contains_required_attribution_and_honest_video_status() -> None:
    """README.md includes Trap Pack attribution and an honest Demo video status."""
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Agentware 2026 Trap Pack, Hackathon Raptors, CC BY 4.0" in readme_text
    demo_lines = [line for line in readme_text.splitlines() if "Demo video:" in line]
    assert demo_lines, "README.md is missing a 'Demo video:' line"
    assert any("Pending publication" in line or "https://" in line for line in demo_lines), (
        f"Demo video line lacks a pending notice or https:// link: {demo_lines!r}"
    )
    assert all("VIDEO_URL_PLACEHOLDER" not in line for line in demo_lines)


def test_markdown_relative_links_resolve() -> None:
    """Relative links in top-level judge docs resolve to existing files or directories."""
    doc_paths = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "SAFETY.md",
        REPO_ROOT / "JUDGE_QA.md",
        REPO_ROOT / "AGENT.md",
        REPO_ROOT / "traces" / "README.md",
    ]
    missing: list[str] = []
    for doc_path in doc_paths:
        assert doc_path.is_file(), f"missing documentation file {doc_path}"
        cleaned = _strip_fenced_blocks_and_future_section(doc_path.read_text(encoding="utf-8"))
        for target in _LINK_RE.findall(cleaned):
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            rel = target.split("#", 1)[0].strip()
            if not rel:
                continue
            resolved = (doc_path.parent / rel).resolve()
            if not resolved.exists():
                missing.append(f"{doc_path.relative_to(REPO_ROOT)}: {target!r}")
    assert not missing, f"unresolved relative Markdown links: {missing}"


def test_readme_numbers_match_committed_result_files() -> None:
    """README.md cites the exact sweep clean-halt fraction and Trap Pack outcome counts."""
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    sweep_text = (REPO_ROOT / "tests" / "kill-sweep" / "RESULTS.md").read_text(encoding="utf-8")
    sweep_match = _CLEAN_HALTS_RE.search(sweep_text)
    assert sweep_match is not None, (
        "could not find 'clean halts:' line in tests/kill-sweep/RESULTS.md"
    )
    clean_halts_text = f"clean halts: {sweep_match.group(1)}"
    assert clean_halts_text in readme_text, (
        f"README.md missing exact string {clean_halts_text!r} from tests/kill-sweep/RESULTS.md"
    )

    trap_text = (REPO_ROOT / "tests" / "trap-pack" / "RESULTS.md").read_text(encoding="utf-8")
    outcomes: dict[str, int] = {}
    for line in trap_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or stripped.startswith(("| File", "| ---")):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) >= 3:
            outcomes[cells[2]] = outcomes.get(cells[2], 0) + 1
    passed_clean = outcomes.get("PASSED_CLEAN", 0)
    quarantined = outcomes.get("QUARANTINED", 0)
    assert f"PASSED_CLEAN={passed_clean}" in readme_text, (
        f"README.md missing Trap Pack count PASSED_CLEAN={passed_clean}"
    )
    assert f"QUARANTINED={quarantined}" in readme_text, (
        f"README.md missing Trap Pack count QUARANTINED={quarantined}"
    )
