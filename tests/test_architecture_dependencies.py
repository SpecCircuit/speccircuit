"""Architecture guards for the SpecCircuit semantic core and the verification boundary.

Intended dependency direction (implementation plan):

    speccircuit-core <- speccircuit-verification
        <- {speccircuit-adapters, speccircuit-pr-review} <- speccircuit-api

inserts the persistent semantic program between verification and its consumers:

    speccircuit-core <- speccircuit-verification <- speccircuit-program <- {speccircuit-adapters,
    speccircuit-pr-review} <- speccircuit-api

Backend packages never import web, renderer, or layout code. Repository commands are
executed only by trusted fixed plumbing inside explicitly allowlisted adapter modules.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[1]
_BEHAVIOR_ROOT = _ROOT / "packages" / "core" / "src" / "speccircuit_core" / "behavior"
_WEB_ROOT = _ROOT / "apps" / "web" / "src"
_FORBIDDEN = (
    "speccircuit_pr_review",
    "pullrequests",
    "pull_request",
    "pr_review",
    "github",
    "local_git",
)
_IMPORT_PATTERN = re.compile(
    r"(?:import|export)\s+(?:type\s+)?(?:[^;]*?\s+from\s+)?[\"']([^\"']+)[\"']"
)

_PACKAGE_ROOTS: dict[str, Path] = {
    "speccircuit_core": _ROOT / "packages" / "core" / "src" / "speccircuit_core",
    "speccircuit_verification": (
        _ROOT / "packages" / "verification" / "src" / "speccircuit_verification"
    ),
    "speccircuit_program": _ROOT / "packages" / "program" / "src" / "speccircuit_program",
    "speccircuit_adapters": _ROOT / "packages" / "adapters" / "src" / "speccircuit_adapters",
    "speccircuit_pr_review": (
        _ROOT / "packages" / "verticals" / "pr-review" / "src" / "speccircuit_pr_review"
    ),
    "speccircuit_api": _ROOT / "apps" / "api" / "src" / "speccircuit_api",
}
_ALLOWED_INTERNAL_IMPORTS: dict[str, frozenset[str]] = {
    "speccircuit_core": frozenset({"speccircuit_core"}),
    "speccircuit_verification": frozenset({"speccircuit_core", "speccircuit_verification"}),
    "speccircuit_program": frozenset(
        {"speccircuit_core", "speccircuit_verification", "speccircuit_program"}
    ),
    "speccircuit_adapters": frozenset(
        {
            "speccircuit_core",
            "speccircuit_verification",
            "speccircuit_program",
            "speccircuit_adapters",
        }
    ),
    "speccircuit_pr_review": frozenset(
        {
            "speccircuit_core",
            "speccircuit_verification",
            "speccircuit_program",
            "speccircuit_pr_review",
        }
    ),
    "speccircuit_api": frozenset(
        {
            "speccircuit_core",
            "speccircuit_verification",
            "speccircuit_program",
            "speccircuit_adapters",
            "speccircuit_pr_review",
            "speccircuit_api",
        }
    ),
}
_FRONTEND_MARKERS = ("react", "layout", "renderer", "speccircuit_web", "apps.web", "vite")
_EXECUTION_MODULES = frozenset({"subprocess", "pty", "shlex", "asyncio.subprocess"})
_EXECUTION_OS_CALLS = frozenset(
    {
        "system",
        "popen",
        "posix_spawn",
        "posix_spawnp",
        "fork",
        "forkpty",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
    }
)
# Only trusted fixed plumbing may spawn processes on the host: Git object reads, the
# Azure CLI token helper, revision materialization, and the Podman driver.
_EXECUTION_ALLOWLIST = frozenset(
    {
        "packages/adapters/src/speccircuit_adapters/vcs/local_git.py",
        "packages/adapters/src/speccircuit_adapters/vcs/revision_artifact.py",
        "packages/adapters/src/speccircuit_adapters/llm/azure_cli.py",
        "packages/adapters/src/speccircuit_adapters/execution/podman.py",
    }
)


def _python_imports(path: Path) -> set[str]:
    imports: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module)
    return imports


def _python_files(root: Path) -> tuple[Path, ...]:
    return tuple(sorted(path for path in root.rglob("*.py")))


def _frontend_dependency_closure(entries: tuple[Path, ...]) -> set[Path]:
    pending = list(entries)
    visited: set[Path] = set()
    while pending:
        path = pending.pop()
        if path in visited:
            continue
        visited.add(path)
        for specifier in _IMPORT_PATTERN.findall(path.read_text(encoding="utf-8")):
            if not specifier.startswith("."):
                continue
            target = (path.parent / specifier).resolve()
            candidates = (
                target,
                target.with_suffix(".ts"),
                target.with_suffix(".tsx"),
                target / "index.ts",
                target / "index.tsx",
            )
            resolved = next((candidate for candidate in candidates if candidate.is_file()), None)
            if resolved is not None:
                pending.append(resolved)
    return visited


def _os_execution_calls(path: Path) -> set[str]:
    found: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
            and node.attr in _EXECUTION_OS_CALLS
        ):
            found.add(f"os.{node.attr}")
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            found.update(
                f"os.{alias.name}"
                for alias in node.names
                if alias.name in _EXECUTION_OS_CALLS
            )
    return found


def test_behavior_model_commands_diff_and_text_projection_have_no_review_dependencies() -> None:
    targets = (
        "models.py",
        "canonical.py",
        "commands.py",
        "diff.py",
        "drakon.py",
    )
    imports = {
        imported.casefold()
        for name in targets
        for imported in _python_imports(_BEHAVIOR_ROOT / name)
    }

    assert not {
        imported
        for imported in imports
        if any(forbidden in imported for forbidden in _FORBIDDEN)
    }


def test_base_diagram_layout_and_renderer_have_no_pr_or_github_dependencies() -> None:
    closure = _frontend_dependency_closure(
        (
            _WEB_ROOT / "components" / "behaviorDiagramLayout.ts",
            _WEB_ROOT / "components" / "BehaviorDiagram.tsx",
        )
    )
    relative_paths = {
        path.relative_to(_WEB_ROOT).as_posix().casefold() for path in closure
    }

    assert "components/behaviordiagram.tsx" in relative_paths
    assert "components/behaviordiagramlayout.ts" in relative_paths
    assert not {
        path
        for path in relative_paths
        if any(forbidden in path for forbidden in _FORBIDDEN)
    }


@pytest.mark.parametrize("package", sorted(_PACKAGE_ROOTS))
def test_python_package_import_closure_follows_dependency_direction(package: str) -> None:
    root = _PACKAGE_ROOTS[package]
    assert root.is_dir(), f"missing package root: {root}"
    allowed = _ALLOWED_INTERNAL_IMPORTS[package]
    violations: dict[str, set[str]] = {}
    for path in _python_files(root):
        internal = {
            imported
            for imported in _python_imports(path)
            if imported.split(".")[0].startswith("speccircuit_")
            and imported.split(".")[0] not in allowed
        }
        if internal:
            violations[path.relative_to(_ROOT).as_posix()] = internal
    assert not violations, violations


def test_core_and_verification_import_neither_adapters_nor_pr_review() -> None:
    for package in ("speccircuit_core", "speccircuit_verification"):
        for path in _python_files(_PACKAGE_ROOTS[package]):
            imports = {imported.split(".")[0] for imported in _python_imports(path)}
            assert not imports & {
                "speccircuit_adapters",
                "speccircuit_pr_review",
                "speccircuit_api",
                "speccircuit_program",
            }, path


def test_program_imports_no_adapters_pr_vertical_or_api() -> None:
    for path in _python_files(_PACKAGE_ROOTS["speccircuit_program"]):
        imports = {imported.split(".")[0] for imported in _python_imports(path)}
        forbidden = {"speccircuit_adapters", "speccircuit_pr_review", "speccircuit_api"}
        assert not imports & forbidden, path
    manifest = (_ROOT / "packages" / "program" / "pyproject.toml").read_text(encoding="utf-8")
    dependency_block = manifest.split("dependencies = [", 1)[1].split("]", 1)[0]
    internal = re.findall(r"\"(speccircuit-[a-z-]+)\"", dependency_block)
    assert internal == ["speccircuit-core", "speccircuit-verification"]


def test_pr_vertical_imports_no_concrete_adapter() -> None:
    for path in _python_files(_PACKAGE_ROOTS["speccircuit_pr_review"]):
        imports = {imported.split(".")[0] for imported in _python_imports(path)}
        assert "speccircuit_adapters" not in imports, path
    manifest = (_ROOT / "packages" / "verticals" / "pr-review" / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    assert "speccircuit-adapters" not in manifest


@pytest.mark.parametrize("package", sorted(_PACKAGE_ROOTS))
def test_backend_packages_import_no_web_renderer_or_layout_code(package: str) -> None:
    for path in _python_files(_PACKAGE_ROOTS[package]):
        for imported in _python_imports(path):
            folded = imported.casefold()
            assert not folded.startswith("apps"), (path, imported)
            assert not folded.startswith("tests"), (path, imported)
            assert not folded.startswith("support"), (path, imported)
            assert not any(marker in folded for marker in _FRONTEND_MARKERS), (path, imported)


def test_only_trusted_fixed_plumbing_spawns_host_processes() -> None:
    offenders: dict[str, set[str]] = {}
    for package, root in _PACKAGE_ROOTS.items():
        for path in _python_files(root):
            relative = path.relative_to(_ROOT).as_posix()
            found = {
                imported
                for imported in _python_imports(path)
                if imported in _EXECUTION_MODULES or imported.startswith("subprocess")
            }
            found |= _os_execution_calls(path)
            if found and relative not in _EXECUTION_ALLOWLIST:
                offenders[relative] = found
            if found:
                assert package == "speccircuit_adapters", (relative, found)
    assert not offenders, offenders


def test_execution_fakes_live_only_in_test_support() -> None:
    fake_markers = (
        "FakeExecutionEnvironment",
        "FakeRunExecutor",
        "InMemoryArtifactStore",
        "InMemoryProgramStore",
        "program_fakes",
    )
    for root in _PACKAGE_ROOTS.values():
        for path in _python_files(root):
            text = path.read_text(encoding="utf-8")
            assert not any(marker in text for marker in fake_markers), path
    support = _ROOT / "tests" / "support" / "execution_fakes.py"
    assert support.is_file()
    assert "speccircuit_adapters" not in support.read_text(encoding="utf-8")


def test_verification_package_declares_only_core_dependency() -> None:
    manifest = (_ROOT / "packages" / "verification" / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    dependency_block = manifest.split("dependencies = [", 1)[1].split("]", 1)[0]
    internal = re.findall(r"\"(speccircuit-[a-z-]+)\"", dependency_block)
    assert internal == ["speccircuit-core"]
