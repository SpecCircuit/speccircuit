"""Deterministic, bounded source collection for PR-review snapshots."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal

from speccircuit_core.graph import WorkspaceResolver, normalize_source_path
from speccircuit_core.models import ChangedFile, OperationContext, PRDiff, PRMetadata, SourceFile
from speccircuit_core.ports import RepositoryComparison, VcsProvider
from speccircuit_core.program import OmissionReason

from .diff_filter import ASSET_SUFFIXES

_SOURCE_SUFFIXES = {".js", ".jsx", ".py", ".ts", ".tsx"}
_JS_IMPORT = re.compile(
    r"(?:\b(?:import|export)\s+(?:[^;]*?\s+from\s+)?|\brequire\s*\(|\bimport\s*\()"
    r"[\"'](\.{1,2}/[^\"']+)[\"']"
)
# Bare specifiers (``@scope/pkg``, ``pkg/sub``); only workspace packages resolve.
_JS_BARE_IMPORT = re.compile(
    r"(?:\b(?:import|export)\s+(?:[^;]*?\s+from\s+)?|\brequire\s*\(|\bimport\s*\()"
    r"[\"']([@A-Za-z0-9_][^\"':]*)[\"']"
)
_MAX_MANIFEST_READS = 200


def _repository_path_set(paths: Iterable[str]) -> set[str]:
    return {normalize_source_path(path) for path in paths}


def _resolve_parts(base: PurePosixPath, relative_parts: Iterable[str]) -> PurePosixPath | None:
    parts = [part for part in base.parts if part not in {"", "."}]
    for part in relative_parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return PurePosixPath(*parts)


def _python_module_candidates(
    source_path: str, module: str | None, level: int, imported_names: Iterable[str]
) -> set[str]:
    parent = PurePosixPath(source_path).parent
    if level:
        base = parent
        for _ in range(level - 1):
            base = base.parent
            if str(base) == ".":
                base = PurePosixPath()
    else:
        base = PurePosixPath()
    module_parts = module.split(".") if module else []
    module_path = _resolve_parts(base, module_parts)
    if module_path is None:
        return set()
    candidates: set[str] = set()
    if module_parts:
        candidates.update({f"{module_path}.py", str(module_path / "__init__.py")})
    for name in imported_names:
        if name != "*":
            child = module_path / name
            candidates.update({f"{child}.py", str(child / "__init__.py")})
    return candidates


def _python_import_candidates(path: str, source: str) -> set[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    candidates: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                candidates.update(_python_module_candidates(path, alias.name, 0, ()))
        elif isinstance(node, ast.ImportFrom):
            candidates.update(
                _python_module_candidates(
                    path,
                    node.module,
                    node.level,
                    (alias.name for alias in node.names),
                )
            )
    return candidates


def _javascript_import_candidates(path: str, source: str) -> set[str]:
    parent = PurePosixPath(path).parent
    candidates: set[str] = set()
    for module in _JS_IMPORT.findall(source):
        module_path = _resolve_parts(parent, module.split("/"))
        if module_path is None:
            continue
        raw = str(module_path)
        candidates.update(
            {
                raw,
                f"{raw}.js",
                f"{raw}.jsx",
                f"{raw}.ts",
                f"{raw}.tsx",
                str(module_path / "index.js"),
                str(module_path / "index.jsx"),
                str(module_path / "index.ts"),
                str(module_path / "index.tsx"),
            }
        )
    return candidates


def _workspace_import_candidates(
    source: str, resolver: WorkspaceResolver | None
) -> set[str]:
    if resolver is None:
        return set()
    candidates: set[str] = set()
    for specifier in _JS_BARE_IMPORT.findall(source):
        candidates.update(resolver.resolve(specifier))
    return candidates


def infer_first_hop_source_paths(
    changed_sources: Mapping[str, str],
    repository_paths: Iterable[str],
    resolver: WorkspaceResolver | None = None,
) -> tuple[str, ...]:
    """Return listed repository files imported directly by changed source files.

    Relative imports come first; workspace-package imports (bare specifiers that a
    ``resolver`` maps into the repository) follow, so a tight file budget still favors
    the change's own neighborhood.
    """

    repository = _repository_path_set(repository_paths)
    relative: set[str] = set()
    workspace: set[str] = set()
    for raw_path, source in sorted(changed_sources.items()):
        path = normalize_source_path(raw_path)
        if path.endswith(".py"):
            relative.update(_python_import_candidates(path, source))
        elif path.endswith((".js", ".jsx", ".ts", ".tsx")):
            relative.update(_javascript_import_candidates(path, source))
            workspace.update(_workspace_import_candidates(source, resolver))
    changed = {normalize_source_path(path) for path in changed_sources}
    local = sorted((relative & repository) - changed)
    packaged = sorted((workspace & repository) - changed - set(local))
    return (*local, *packaged)


def workspace_resolver(
    repository_paths: Iterable[str], read_file: Callable[[str], SourceFile]
) -> WorkspaceResolver:
    """A lazily-reading workspace resolver over one revision's repository listing."""

    return WorkspaceResolver(
        repository_paths,
        lambda path: read_file(path).content,
        max_manifest_reads=_MAX_MANIFEST_READS,
    )


@dataclass(frozen=True, slots=True)
class SourceCollection:
    """One side's collected sources plus every requested path that was not collected.

    ``requested`` lists every path the collector decided it needed, in request order;
    each one is either a key of ``sources`` or a key of ``omitted`` with a reason code.
    ``limit_reached`` records that the file budget stopped discovery, so paths beyond it
    were never even requested.
    """

    sources: dict[str, str]
    requested: tuple[str, ...]
    omitted: dict[str, OmissionReason] = field(default_factory=dict)
    limit_reached: bool = False


def _side_path(changed: ChangedFile, side: Literal["base", "head"]) -> str | None:
    if side == "head":
        return None if changed.status == "deleted" else changed.path
    return None if changed.status == "added" else (changed.old_path or changed.path)


def _is_binary_text(content: str) -> bool:
    return "\x00" in content


def _collect_source_snapshot(
    diff: PRDiff,
    repository_paths: Iterable[str],
    read_file: Callable[[str], SourceFile],
    max_files: int,
    *,
    max_dependency_depth: int,
    side: Literal["base", "head"],
    source_suffixes: frozenset[str],
    resolver: WorkspaceResolver | None = None,
) -> SourceCollection:
    """Fetch changed source first, then bounded local import neighborhoods breadth-first.

    A changed source file that cannot be read fails the collection (it is the reviewed
    change itself). A dependency that cannot be read, is binary, or does not fit the file
    budget is recorded in ``omitted`` with a reason instead of being dropped silently.
    """

    if max_files < 1:
        raise ValueError("max_files must be positive")
    if max_dependency_depth < 0:
        raise ValueError("max_dependency_depth must be non-negative")
    if side not in {"base", "head"}:
        raise ValueError("side must be 'base' or 'head'")
    repository = _repository_path_set(repository_paths)
    selected_paths: set[str] = set()
    for changed in diff.files:
        raw_path = _side_path(changed, side)
        if raw_path is None:
            continue
        path = normalize_source_path(raw_path)
        if PurePosixPath(path).suffix.lower() in source_suffixes:
            selected_paths.add(path)
    changed_paths = sorted(selected_paths)
    if len(changed_paths) > max_files:
        raise ValueError("changed source files exceed max_files")

    requested: list[str] = list(changed_paths)
    omitted: dict[str, OmissionReason] = {}
    sources: dict[str, str] = {}
    frontier: dict[str, str] = {}
    for path in changed_paths:
        content = read_file(path).content
        if _is_binary_text(content):
            omitted[path] = "binary"
            continue
        sources[path] = content
        frontier[path] = content

    seen = set(changed_paths)
    limit_reached = False
    for _depth in range(max_dependency_depth):
        candidates = (
            infer_first_hop_source_paths(frontier, repository, resolver) if frontier else ()
        )
        next_frontier: dict[str, str] = {}
        for path in candidates:
            if path in seen:
                continue
            seen.add(path)
            requested.append(path)
            if len(sources) >= max_files:
                omitted[path] = "limit"
                limit_reached = True
                continue
            try:
                source = read_file(path)
            except Exception:  # recorded below; a dependency read never aborts collection
                omitted[path] = "read_error"
                continue
            if _is_binary_text(source.content):
                omitted[path] = "binary"
                continue
            sources[path] = source.content
            next_frontier[path] = source.content
        frontier = next_frontier
        if not frontier or len(sources) >= max_files:
            if frontier and max_dependency_depth > _depth + 1:
                limit_reached = True
            break
    return SourceCollection(
        sources=dict(sources),
        requested=tuple(requested),
        omitted=omitted,
        limit_reached=limit_reached,
    )


def _collect_source_paths(
    diff: PRDiff,
    repository_paths: Iterable[str],
    read_file: Callable[[str], SourceFile],
    max_files: int,
    *,
    max_dependency_depth: int,
    side: Literal["base", "head"],
    source_suffixes: frozenset[str],
) -> dict[str, str]:
    return _collect_source_snapshot(
        diff,
        repository_paths,
        read_file,
        max_files,
        max_dependency_depth=max_dependency_depth,
        side=side,
        source_suffixes=source_suffixes,
    ).sources


def collect_source_snapshot(
    metadata: PRMetadata,
    diff: PRDiff,
    repository_paths: Iterable[str],
    vcs: VcsProvider,
    context: OperationContext,
    max_files: int,
    *,
    max_dependency_depth: int = 5,
    revision: str | None = None,
    side: Literal["base", "head"] = "head",
) -> SourceCollection:
    """Collect a provider PR's bounded changed-source neighborhood with its omissions."""

    paths = tuple(repository_paths)

    def read_file(path: str) -> SourceFile:
        return vcs.get_file(metadata, path, context, revision=revision)

    return _collect_source_snapshot(
        diff,
        paths,
        read_file,
        max_files,
        max_dependency_depth=max_dependency_depth,
        side=side,
        source_suffixes=frozenset(_SOURCE_SUFFIXES),
        resolver=workspace_resolver(paths, read_file),
    )


def collect_source_paths(
    metadata: PRMetadata,
    diff: PRDiff,
    repository_paths: Iterable[str],
    vcs: VcsProvider,
    context: OperationContext,
    max_files: int,
    *,
    max_dependency_depth: int = 5,
    revision: str | None = None,
    side: Literal["base", "head"] = "head",
) -> dict[str, str]:
    """Collect a provider PR's bounded changed-source neighborhood."""

    return collect_source_snapshot(
        metadata,
        diff,
        repository_paths,
        vcs,
        context,
        max_files,
        max_dependency_depth=max_dependency_depth,
        revision=revision,
        side=side,
    ).sources


def collect_comparison_source_snapshot(
    repository: RepositoryComparison,
    diff: PRDiff,
    repository_paths: Iterable[str],
    revision: str,
    max_files: int,
    *,
    max_dependency_depth: int = 5,
    side: Literal["base", "head"] = "head",
    source_suffixes: frozenset[str] = frozenset({".js", ".jsx", ".ts", ".tsx"}),
) -> SourceCollection:
    """Collect a local immutable comparison's neighborhood with its omissions."""

    paths = tuple(repository_paths)

    def read_file(path: str) -> SourceFile:
        return repository.read_file(revision, path)

    return _collect_source_snapshot(
        diff,
        paths,
        read_file,
        max_files,
        max_dependency_depth=max_dependency_depth,
        side=side,
        source_suffixes=source_suffixes,
        resolver=workspace_resolver(paths, read_file),
    )


def collect_comparison_source_paths(
    repository: RepositoryComparison,
    diff: PRDiff,
    repository_paths: Iterable[str],
    revision: str,
    max_files: int,
    *,
    max_dependency_depth: int = 5,
    side: Literal["base", "head"] = "head",
    source_suffixes: frozenset[str] = frozenset({".js", ".jsx", ".ts", ".tsx"}),
) -> dict[str, str]:
    """Collect a local immutable comparison's bounded changed-source neighborhood."""

    return collect_comparison_source_snapshot(
        repository,
        diff,
        repository_paths,
        revision,
        max_files,
        max_dependency_depth=max_dependency_depth,
        side=side,
        source_suffixes=source_suffixes,
    ).sources


# Generated and enormous; never read line by line, so never worth the snapshot space.
LOCKFILE_NAMES = frozenset(
    {
        "Cargo.lock",
        "Gemfile.lock",
        "composer.lock",
        "go.sum",
        "package-lock.json",
        "pnpm-lock.yaml",
        "poetry.lock",
        "uv.lock",
        "yarn.lock",
    }
)


def is_source_path(path: str) -> bool:
    return PurePosixPath(path).suffix.lower() in _SOURCE_SUFFIXES


def code_sources(sources: Mapping[str, str]) -> dict[str, str]:
    """Drop the changed documents a snapshot carries for the reviewer, keeping code."""

    return {path: source for path, source in sources.items() if is_source_path(path)}


def collect_changed_document_snapshot(
    metadata: PRMetadata,
    diff: PRDiff,
    vcs: VcsProvider,
    context: OperationContext,
    *,
    revision: str,
    side: Literal["base", "head"],
    max_files: int,
    max_chars: int,
) -> SourceCollection:
    """Read the changed non-code text files on one side, recording every omission.

    Binary assets are omitted as ``binary``, lockfiles as ``unsupported_language``, files
    over ``max_chars`` or past ``max_files`` as ``limit``, unreadable files as
    ``read_error``, and content containing NUL bytes as ``binary``.
    """

    if max_files < 0:
        raise ValueError("max_files must be non-negative")
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    paths: set[str] = set()
    omitted: dict[str, OmissionReason] = {}
    for changed in diff.files:
        raw_path = _side_path(changed, side)
        if raw_path is None:
            continue
        path = normalize_source_path(raw_path)
        pure = PurePosixPath(path)
        if is_source_path(path):
            continue
        if pure.suffix.lower() in ASSET_SUFFIXES:
            omitted[path] = "binary"
        elif pure.name in LOCKFILE_NAMES:
            omitted[path] = "unsupported_language"
        else:
            paths.add(path)
    documents: dict[str, str] = {}
    limit_reached = False
    for path in sorted(paths):
        if len(documents) >= max_files:
            omitted[path] = "limit"
            limit_reached = True
            continue
        try:
            content = vcs.get_file(metadata, path, context, revision=revision).content
        except Exception:  # recorded; a changed document is optional reviewer context
            omitted[path] = "read_error"
            continue
        if _is_binary_text(content):
            omitted[path] = "binary"
        elif len(content) > max_chars:
            omitted[path] = "limit"
        else:
            documents[path] = content
    return SourceCollection(
        sources=documents,
        requested=tuple(sorted(paths | set(omitted))),
        omitted=omitted,
        limit_reached=limit_reached,
    )


def collect_changed_documents(
    metadata: PRMetadata,
    diff: PRDiff,
    vcs: VcsProvider,
    context: OperationContext,
    *,
    revision: str,
    side: Literal["base", "head"],
    max_files: int,
    max_chars: int,
) -> dict[str, str]:
    """Read the changed non-code text files (docs, instructions, config) on one side.

    A change that ships instructions with the code enforcing them can only be checked
    by reading both, so these join the snapshot the reviewer's get_file reads. Binary
    assets, lockfiles, and files over ``max_chars`` are skipped; at most ``max_files``.
    ``collect_changed_document_snapshot`` returns the same documents with the reasons.
    """

    return collect_changed_document_snapshot(
        metadata,
        diff,
        vcs,
        context,
        revision=revision,
        side=side,
        max_files=max_files,
        max_chars=max_chars,
    ).sources


_TEST_PATH = re.compile(r"(?:^|/)(?:__tests__|tests?)/|\.(?:test|spec|nodetest)\.[^/]+$")


def _first_hop(
    path: str,
    content: str,
    repository: set[str],
    resolver: WorkspaceResolver | None,
) -> set[str]:
    if path.endswith(".py"):
        found = _python_import_candidates(path, content)
    else:
        found = _javascript_import_candidates(path, content)
        found |= _workspace_import_candidates(content, resolver)
    return found & repository


def _package_name(path: str, read: Callable[[str], str | None]) -> str | None:
    """The ``name`` of the nearest enclosing package.json, if any."""

    directory = PurePosixPath(path).parent
    while str(directory) not in {"", "."}:
        manifest = read(f"{directory}/package.json")
        if manifest is not None:
            match = re.search(r'"name"\s*:\s*"([^"]+)"', manifest)
            return match.group(1) if match else None
        directory = directory.parent
    return None


def _import_tokens(path: str, read: Callable[[str], str | None]) -> set[str]:
    """Text an importer of ``path`` must contain: its module stem or its package name."""

    pure = PurePosixPath(path)
    tokens = {pure.parent.name if pure.stem == "index" else pure.stem}
    package = _package_name(path, read)
    if package:
        tokens.add(package)
    return {token for token in tokens if token}


def collect_dependent_sources(
    changed_paths: Iterable[str],
    files: Mapping[str, str],
    *,
    exclude: Iterable[str],
    max_files: int,
    resolver: WorkspaceResolver | None = None,
) -> SourceCollection:
    """Unchanged files that import a changed source file, most connected first.

    Import collection only follows edges out of the change, so code that consumes a
    changed module (a component that renders what a changed helper returns, a switch
    keyed on a value a changed script rewrites) never reaches the snapshot. ``files``
    is a whole-revision text index; a candidate must name a changed file's module stem
    or package in its text, and is kept only when its resolved imports reach that file
    directly or through one re-exporting ``index`` module. Non-test importers rank
    before tests; ties go to the importer reaching more changed files, then path order.
    Importers past ``max_files`` are recorded as omitted with reason ``limit``.
    """

    if max_files < 0:
        raise ValueError("max_files must be non-negative")
    repository = set(files)
    targets = {
        normalize_source_path(path)
        for path in changed_paths
        if PurePosixPath(path).suffix.lower() in _SOURCE_SUFFIXES
    } & repository
    if not targets or max_files == 0:
        return SourceCollection(sources={}, requested=())
    tokens: set[str] = set()
    for target in targets:
        tokens |= _import_tokens(target, files.get)
    if resolver is None:
        resolver = WorkspaceResolver(
            repository, files.get, max_manifest_reads=_MAX_MANIFEST_READS
        )
    skip = {normalize_source_path(path) for path in exclude} | targets
    hops: dict[str, set[str]] = {}

    def reach(path: str, content: str) -> set[str]:
        direct = _first_hop(path, content, repository, resolver)
        reached = direct & targets
        for imported in direct - targets:
            if PurePosixPath(imported).stem != "index":
                continue
            if imported not in hops:
                hops[imported] = _first_hop(imported, files[imported], repository, resolver)
            reached |= hops[imported] & targets
        return reached

    ranked: list[tuple[bool, int, str]] = []
    for path, content in files.items():
        if path in skip or PurePosixPath(path).suffix.lower() not in _SOURCE_SUFFIXES:
            continue
        if not any(token in content for token in tokens):
            continue
        reached = reach(path, content)
        if reached:
            ranked.append((bool(_TEST_PATH.search(path)), -len(reached), path))
    ranked.sort()
    selected = [path for _, _, path in ranked[:max_files]]
    omitted: dict[str, OmissionReason] = {path: "limit" for _, _, path in ranked[max_files:]}
    return SourceCollection(
        sources={path: files[path] for path in selected},
        requested=tuple(path for _, _, path in ranked),
        omitted=omitted,
        limit_reached=bool(omitted),
    )
