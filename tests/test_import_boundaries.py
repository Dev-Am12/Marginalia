"""AST-based architectural boundary checks and mutation tests."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

_POLICY_ALLOWED = {
    "__future__",
    "typing",
    "dataclasses",
    "enum",
    "re",
    "json",
    "hashlib",
    "fnmatch",
    "ipaddress",
    "collections",
    "functools",
    "itertools",
    "math",
    "decimal",
    "fractions",
    "abc",
    "types",
    "copy",
    "operator",
    "string",
    "unicodedata",
    "datetime",
    "pydantic",
    "urllib",
}
_STDLIB = set(sys.stdlib_module_names)


def _python_files(directory: Path) -> list[Path]:
    return sorted(directory.rglob("*.py")) if directory.exists() else []


def _module_name(node: ast.Import | ast.ImportFrom) -> str:
    if isinstance(node, ast.Import):
        return node.names[0].name
    return node.module or ""


def _import_roots(path: Path) -> list[tuple[str, int]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as error:
        return [(f"cannot parse {path}: {error}", 0)]
    imports: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.Import):
                imports.extend((alias.name, node.lineno) for alias in node.names)
            elif node.level:
                imports.append(("<relative>", node.lineno))
            else:
                imports.append((_module_name(node), node.lineno))
    return imports


def check_policy_imports(root: Path) -> list[str]:
    """Check policy imports and impurity-inducing calls."""
    violations: list[str] = []
    policy_dir = root / "src" / "marginalia" / "policy"
    for path in _python_files(policy_dir):
        relative = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as error:
            violations.append(f"{relative}: cannot parse: {error}")
            continue
        for imported in ast.walk(tree):
            if isinstance(imported, ast.Import):
                import_names = [(alias.name, imported.lineno, 0) for alias in imported.names]
            elif isinstance(imported, ast.ImportFrom):
                import_names = [(imported.module or "", imported.lineno, imported.level)]
            else:
                continue
            for module, line_number, level in import_names:
                top_level = module.split(".", maxsplit=1)[0]
                allowed = (
                    level == 1
                    or (level == 0 and top_level in _POLICY_ALLOWED and top_level != "urllib")
                    or (level == 0 and module == "urllib.parse")
                    or (level == 0 and module.startswith("urllib.parse."))
                    or (level == 0 and module in {"marginalia.policy", "marginalia.policy.*"})
                    or (level == 0 and module.startswith("marginalia.policy."))
                )
                if not allowed:
                    violations.append(f"{relative}:{line_number}: disallowed import {module}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in {
                    "open",
                    "eval",
                    "exec",
                    "compile",
                    "__import__",
                    "input",
                }:
                    violations.append(f"{relative}:{node.lineno}: forbidden call {node.func.id}")
                if isinstance(node.func, ast.Attribute) and node.func.attr in {
                    "now",
                    "today",
                    "utcnow",
                }:
                    violations.append(
                        f"{relative}:{node.lineno}: forbidden clock call {node.func.attr}"
                    )
    return violations


def _check_stdlib_boundary(path: Path, root: Path, allowed_extra: set[str]) -> list[str]:
    violations: list[str] = []
    for module, line_number in _import_roots(path):
        top_level = module.split(".", maxsplit=1)[0]
        is_stdlib = top_level in _STDLIB
        is_allowed_extra = module in allowed_extra
        if not is_stdlib and not is_allowed_extra:
            violations.append(
                f"{path.relative_to(root).as_posix()}:{line_number}: disallowed import {module}"
            )
    return violations


def check_audit_chain_imports(root: Path) -> list[str]:
    """Require audit/chain.py imports to be standard-library modules."""
    chain = root / "src" / "marginalia" / "audit" / "chain.py"
    return _check_stdlib_boundary(chain, root, set()) if chain.exists() else []


def check_supervisor_imports(root: Path) -> list[str]:
    """Allow stdlib, audit.chain, and modules within supervisor/ itself."""
    violations: list[str] = []
    directory = root / "src" / "marginalia" / "supervisor"
    for path in _python_files(directory):
        for module, line_number in _import_roots(path):
            top_level = module.split(".", maxsplit=1)[0]
            allowed_marginalia = (
                module == "marginalia.audit.chain"
                or module
                in {
                    "marginalia.supervisor",
                    "marginalia.supervisor.*",
                }
                or module.startswith("marginalia.supervisor.")
            )
            if top_level not in _STDLIB and not allowed_marginalia:
                violations.append(
                    f"{path.relative_to(root).as_posix()}:{line_number}: disallowed import {module}"
                )
    return violations


def check_tool_import_boundaries(root: Path) -> list[str]:
    """Restrict tool imports to gateway/tests and local staging helpers."""
    violations: list[str] = []
    source_root = root / "src" / "marginalia"
    for path in _python_files(source_root):
        relative = path.relative_to(source_root)
        in_tools = bool(relative.parts) and relative.parts[0] == "tools"
        in_gateway = bool(relative.parts) and relative.parts[0] == "gateway"
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as error:
            violations.append(f"{path.relative_to(root).as_posix()}: cannot parse: {error}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [(alias.name, 0, None) for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [(node.module or "", node.level, node.lineno)]
            else:
                continue
            for module, level, line_number in modules:
                if not module.startswith("marginalia.tools"):
                    if in_tools and level > 0 and module not in {"staging"}:
                        violations.append(
                            f"{path.relative_to(root).as_posix()}:{line_number}: "
                            f"tools local import is not a staging helper: {module}"
                        )
                    continue
                if in_tools:
                    if module == "marginalia.tools.staging":
                        continue
                    violations.append(
                        f"{path.relative_to(root).as_posix()}:{line_number}: "
                        f"tools import other tool module {module}"
                    )
                elif not in_gateway:
                    violations.append(
                        f"{path.relative_to(root).as_posix()}:{line_number}: "
                        f"only gateway may import tools: {module}"
                    )
    return violations


def check_global_safety(root: Path) -> list[str]:
    """Check all package sources for forbidden constructs and subprocess imports."""
    violations: list[str] = []
    source_root = root / "src" / "marginalia"
    for path in _python_files(source_root):
        relative = path.relative_to(source_root)
        approved_subprocess = bool(relative.parts) and relative.parts[0] in {
            "supervisor",
            "ingest",
            "launcher",
        }
        approved_killpg = bool(relative.parts) and relative.parts[0] == "supervisor"
        relative_path = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as error:
            violations.append(f"{relative_path}: cannot parse: {error}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imported = (
                    [alias.name.split(".", maxsplit=1)[0] for alias in node.names]
                    if isinstance(node, ast.Import)
                    else [(node.module or "").split(".", maxsplit=1)[0]]
                )
                for module in imported:
                    if module in {"pickle", "marshal"}:
                        violations.append(
                            f"{relative_path}:{node.lineno}: forbidden import {module}"
                        )
                    if module == "subprocess" and not approved_subprocess:
                        violations.append(
                            f"{relative_path}:{node.lineno}: subprocess import outside "
                            "approved package"
                        )
                if isinstance(node, ast.ImportFrom) and node.module == "os":
                    for alias in node.names:
                        if alias.name in {"system", "getppid"}:
                            violations.append(
                                f"{relative_path}:{node.lineno}: forbidden os.{alias.name} import"
                            )
                        if alias.name == "killpg" and not approved_killpg:
                            violations.append(
                                f"{relative_path}:{node.lineno}: os.killpg import outside "
                                "supervisor package"
                            )
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
                    violations.append(
                        f"{relative_path}:{node.lineno}: forbidden call {node.func.id}"
                    )
                if isinstance(node.func, ast.Attribute) and node.func.attr in {"system", "getppid"}:
                    if isinstance(node.func.value, ast.Name) and node.func.value.id == "os":
                        violations.append(
                            f"{relative_path}:{node.lineno}: forbidden os.{node.func.attr}"
                        )
                # Detect os.killpg() calls / attribute accesses outside supervisor/.
                if isinstance(node.func, ast.Attribute) and node.func.attr == "killpg":
                    if not approved_killpg:
                        violations.append(
                            f"{relative_path}:{node.lineno}: os.killpg call outside "
                            "supervisor package"
                        )
                # Detect getattr-based killpg usage outside supervisor/.
                if (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "getattr"
                    and len(node.args) >= 2
                ):
                    second_arg = node.args[1]
                    if isinstance(second_arg, ast.Constant) and second_arg.value == "killpg":
                        if not approved_killpg:
                            violations.append(
                                f"{relative_path}:{node.lineno}: killpg via getattr outside "
                                "supervisor package"
                            )
                # Also detect string-based killpg lookups: getattr(os, "kill" + "pg").
                if (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "getattr"
                    and len(node.args) >= 2
                ):
                    second_arg = node.args[1]
                    if isinstance(second_arg, ast.BinOp) and isinstance(second_arg.op, ast.Add):
                        left = second_arg.left
                        right = second_arg.right
                        if (
                            isinstance(left, ast.Constant)
                            and isinstance(right, ast.Constant)
                            and isinstance(left.value, str)
                            and isinstance(right.value, str)
                            and left.value + right.value == "killpg"
                            and not approved_killpg
                        ):
                            violations.append(
                                f"{relative_path}:{node.lineno}: killpg via getattr outside "
                                "supervisor package"
                            )
                if any(
                    keyword.arg == "shell"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is True
                    for keyword in node.keywords
                ):
                    violations.append(f"{relative_path}:{node.lineno}: forbidden shell=True")
            elif isinstance(node, ast.Attribute) and node.attr == "killpg":
                if not approved_killpg:
                    violations.append(
                        f"{relative_path}:{node.lineno}: os.killpg attribute access outside "
                        "supervisor package"
                    )
            elif isinstance(node, ast.ExceptHandler):
                if node.type is None:
                    violations.append(f"{relative_path}:{node.lineno}: forbidden bare except")
                if node.body and all(isinstance(statement, ast.Pass) for statement in node.body):
                    violations.append(
                        f"{relative_path}:{node.lineno}: forbidden pass-only except handler"
                    )
    return violations


def _write_module(root: Path, relative_path: str, content: str) -> None:
    module_path = root / relative_path
    module_path.parent.mkdir(parents=True, exist_ok=True)
    module_path.write_text(content, encoding="utf-8")


def test_policy_checker_reports_imports_calls_and_clock_access(tmp_path: Path) -> None:
    _write_module(
        tmp_path,
        "src/marginalia/policy/bad.py",
        "import os\nopen('x')\nfrom datetime import datetime\ndatetime.now()\n",
    )
    violations = check_policy_imports(tmp_path)
    assert any("disallowed import os" in violation for violation in violations)
    assert any("forbidden call open" in violation for violation in violations)
    assert any("forbidden clock call now" in violation for violation in violations)


def test_policy_checker_rejects_non_parse_urllib_and_allows_collections_abc(
    tmp_path: Path,
) -> None:
    _write_module(
        tmp_path,
        "src/marginalia/policy/bad.py",
        "import urllib.request\nfrom collections.abc import Sequence\n",
    )
    violations = check_policy_imports(tmp_path)
    assert any("disallowed import urllib.request" in error for error in violations)
    assert not any("collections.abc" in error for error in violations)


def test_policy_cannot_import_gateway_or_tools(tmp_path: Path) -> None:
    _write_module(
        tmp_path,
        "src/marginalia/policy/bad.py",
        "import marginalia.gateway.gateway\nimport marginalia.tools.staging\n",
    )
    violations = check_policy_imports(tmp_path)
    assert any("disallowed import marginalia.gateway.gateway" in error for error in violations)
    assert any("disallowed import marginalia.tools.staging" in error for error in violations)


def test_tool_import_boundaries_allow_gateway_and_test_imports_but_reject_others(
    tmp_path: Path,
) -> None:
    _write_module(tmp_path, "src/marginalia/gateway/g.py", "from marginalia.tools import dummy\n")
    _write_module(tmp_path, "src/marginalia/other.py", "import marginalia.tools.dummy\n")
    _write_module(tmp_path, "src/marginalia/tools/a.py", "from marginalia.tools import dummy\n")
    _write_module(tmp_path, "src/marginalia/tools/b.py", "from .staging import helper\n")
    _write_module(tmp_path, "tests/test_fake.py", "import marginalia.tools.dummy\n")
    violations = check_tool_import_boundaries(tmp_path)
    assert any("only gateway may import tools" in error for error in violations)
    assert any("tools import other tool module" in error for error in violations)
    assert not any("gateway/g.py" in error for error in violations)
    assert not any("tools/b.py" in error for error in violations)


def test_policy_checker_allows_one_level_relative_import_only(tmp_path: Path) -> None:
    _write_module(
        tmp_path,
        "src/marginalia/policy/relative.py",
        "from .rules import Rule\nfrom ..outside import Value\n",
    )
    violations = check_policy_imports(tmp_path)
    assert any("disallowed import outside" in error for error in violations)
    assert not any("disallowed import rules" in error for error in violations)


def test_audit_and_supervisor_checkers_report_boundary_imports(tmp_path: Path) -> None:
    _write_module(tmp_path, "src/marginalia/audit/chain.py", "import httpx\n")
    _write_module(tmp_path, "src/marginalia/supervisor/bad.py", "import pydantic\n")
    assert any("disallowed import httpx" in error for error in check_audit_chain_imports(tmp_path))
    assert any(
        "disallowed import pydantic" in error for error in check_supervisor_imports(tmp_path)
    )


def test_supervisor_checker_allows_local_imports_and_rejects_other_marginalia(
    tmp_path: Path,
) -> None:
    _write_module(
        tmp_path,
        "src/marginalia/supervisor/local.py",
        "from marginalia.supervisor import procs\nimport marginalia.supervisor.core\n",
    )
    assert check_supervisor_imports(tmp_path) == []

    disallowed = {
        "control": "import marginalia.control\n",
        "audit_log": "from marginalia.audit.log import AuditLog\n",
        "third_party": "import pydantic\n",
    }
    for name, source in disallowed.items():
        root = tmp_path / name
        _write_module(root, "src/marginalia/supervisor/bad.py", source)
        violations = check_supervisor_imports(root)
        assert violations, f"checker passed violating import: {name}"


def test_global_checker_reports_forbidden_constructs_and_import_locations(tmp_path: Path) -> None:
    _write_module(
        tmp_path,
        "src/marginalia/other.py",
        "import subprocess\nimport pickle\n"
        "eval('x')\nsubprocess.run([], shell=True)\ntry:\n    pass\nexcept:\n    pass\n",
    )
    violations = check_global_safety(tmp_path)
    assert any("subprocess import outside approved package" in error for error in violations)
    assert any("forbidden import pickle" in error for error in violations)
    assert any("forbidden call eval" in error for error in violations)
    assert any("forbidden shell=True" in error for error in violations)
    assert any("forbidden bare except" in error for error in violations)


def test_global_checker_rejects_os_process_inspection(tmp_path: Path) -> None:
    _write_module(tmp_path, "src/marginalia/other.py", "import os\nos.system('x')\nos.getppid()\n")
    violations = check_global_safety(tmp_path)
    assert any("forbidden os.system" in error for error in violations)
    assert any("forbidden os.getppid" in error for error in violations)


def test_global_checker_rejects_imported_os_process_functions(tmp_path: Path) -> None:
    _write_module(
        tmp_path,
        "src/marginalia/other.py",
        "from os import system, getppid\n",
    )
    violations = check_global_safety(tmp_path)
    assert any("forbidden os.system import" in error for error in violations)
    assert any("forbidden os.getppid import" in error for error in violations)


def test_global_checker_rejects_typed_pass_only_handlers(tmp_path: Path) -> None:
    _write_module(
        tmp_path,
        "src/marginalia/other.py",
        "try:\n    operation()\nexcept ValueError:\n    pass\n",
    )
    violations = check_global_safety(tmp_path)
    assert any("pass-only except handler" in error for error in violations)


def test_subprocess_is_allowed_only_in_first_package_path_part(tmp_path: Path) -> None:
    _write_module(tmp_path, "src/marginalia/other/supervisor/bad.py", "import subprocess\n")
    _write_module(tmp_path, "src/marginalia/supervisor/allowed.py", "import subprocess\n")
    _write_module(tmp_path, "src/marginalia/launcher/allowed.py", "import subprocess\n")
    violations = check_global_safety(tmp_path)
    assert any("other/supervisor/bad.py" in error for error in violations)
    assert not any("supervisor/allowed.py" in error for error in violations)
    assert not any("launcher/allowed.py" in error for error in violations)


def test_killpg_allowed_only_in_supervisor(tmp_path: Path) -> None:
    """Mutation test: os.killpg usage outside supervisor/ is rejected."""
    # Direct os.killpg call outside supervisor/ — rejected.
    _write_module(
        tmp_path,
        "src/marginalia/other.py",
        "import os\nos.killpg(42, 9)\n",
    )
    violations = check_global_safety(tmp_path)
    assert any("os.killpg call outside supervisor" in error for error in violations)

    # from os import killpg outside supervisor/ — rejected.
    root2 = tmp_path / "from_import"
    _write_module(
        root2,
        "src/marginalia/other.py",
        "from os import killpg\n",
    )
    violations2 = check_global_safety(root2)
    assert any("os.killpg import outside supervisor" in error for error in violations2)

    # getattr(os, "killpg") outside supervisor/ — rejected.
    root3 = tmp_path / "getattr_literal"
    _write_module(
        root3,
        "src/marginalia/gateway/bad.py",
        'import os\ngetattr(os, "killpg")(42, 9)\n',
    )
    violations3 = check_global_safety(root3)
    assert any("killpg via getattr outside supervisor" in error for error in violations3)

    # getattr(os, "kill" + "pg") outside supervisor/ — rejected.
    root4 = tmp_path / "getattr_concat"
    _write_module(
        root4,
        "src/marginalia/ingest/bad.py",
        'import os\ngetattr(os, "kill" + "pg")(42, 9)\n',
    )
    violations4 = check_global_safety(root4)
    assert any("killpg via getattr outside supervisor" in error for error in violations4)


def test_killpg_allowed_inside_supervisor(tmp_path: Path) -> None:
    """Positive case: killpg usage inside supervisor/ is allowed."""
    _write_module(
        tmp_path,
        "src/marginalia/supervisor/procs.py",
        'import os\ngetattr(os, "kill" + "pg")(42, 9)\n',
    )
    violations = check_global_safety(tmp_path)
    assert not any("killpg" in error for error in violations)


def test_real_repository_passes_every_boundary_checker() -> None:
    repository_root = Path(__file__).resolve().parents[1]
    violations = (
        check_policy_imports(repository_root)
        + check_audit_chain_imports(repository_root)
        + check_supervisor_imports(repository_root)
        + check_tool_import_boundaries(repository_root)
        + check_global_safety(repository_root)
    )
    assert violations == []
