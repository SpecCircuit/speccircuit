"""Deterministic snapshot coverage and typed changed scope.

Coverage is computed from what the collectors requested, read, and omitted, plus the
changed-source graph. Every requested path ends up either collected or omitted with a
reason code; provider truncation is an explicit input, never inferred silently. Nothing
here reads a provider or the filesystem, so identical inputs give identical digests.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from speccircuit_core.graph import (
    GraphIndexer,
    extract_changed_ranges,
    map_changed_ranges,
    normalize_source_path,
)
from speccircuit_core.models import PRDiff
from speccircuit_core.program import (
    MAX_COVERAGE_PATHS,
    ChangedFile,
    ChangedScope,
    OmissionReason,
    OmittedPath,
    ReverseEdgeCoverage,
    SnapshotCoverage,
)

from .diff_filter import ASSET_SUFFIXES
from .sources import (
    _JS_IMPORT,
    SourceCollection,
    _python_module_candidates,
    _resolve_parts,
    is_source_path,
)

MAX_UNRESOLVED_SAMPLES = 50
_SAMPLE_CHARS = 256

# A changed file in one of these languages that the active source suffixes cannot read is
# reported as an unsupported language rather than a generic omission.
_LANGUAGE_BY_SUFFIX = {
    ".c": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cs": "csharp",
    ".dart": "dart",
    ".ex": "elixir",
    ".exs": "elixir",
    ".go": "go",
    ".h": "c",
    ".hpp": "cpp",
    ".java": "java",
    ".js": "javascript",
    ".jsx": "javascript",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".lua": "lua",
    ".m": "objective_c",
    ".php": "php",
    ".pl": "perl",
    ".py": "python",
    ".r": "r",
    ".rb": "ruby",
    ".rs": "rust",
    ".scala": "scala",
    ".sh": "shell",
    ".sql": "sql",
    ".swift": "swift",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".vue": "vue",
}
_REASON_PRIORITY: dict[str, int] = {
    "provider_truncated": 0,
    "secret_filtered": 1,
    "read_error": 2,
    "binary": 3,
    "unsupported_language": 4,
    "limit": 5,
}
_NON_CODE_IMPORT_SUFFIXES = frozenset(
    {".css", ".scss", ".sass", ".less", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp",
     ".json", ".html", ".md", ".txt", ".wasm"}
)
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


@dataclass(frozen=True, slots=True)
class ProviderTruncation:
    """Explicit provider-side incompleteness signal for one snapshot.

    The VCS adapters own detection (for example GitHub's truncated recursive tree or the
    compare file cap); the flow passes their signal here. Paths the provider named but
    could not list become ``provider_truncated`` omissions.
    """

    tree_truncated: bool = False
    compare_truncated: bool = False
    omitted_paths: tuple[str, ...] = ()


NO_PROVIDER_TRUNCATION = ProviderTruncation()

# Receives (run_id, side, coverage) for each collected snapshot; persistence is the
# composition root's concern.
CoverageSink = Callable[[str, Literal["base", "head"], SnapshotCoverage], None]


def language_label(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    return _LANGUAGE_BY_SUFFIX.get(suffix, suffix.lstrip(".")[:64] or "unknown")


def excluded_path_reason(path: str) -> OmissionReason:
    """Reason a diff filter's exclusion is reported under in coverage.

    Added binary assets are ``binary``; data documents and sources outside the active
    suffixes are content the analyzer does not read, ``unsupported_language``.
    """

    if PurePosixPath(path).suffix.lower() in ASSET_SUFFIXES:
        return "binary"
    return "unsupported_language"


def excluded_changed_paths(
    original: PRDiff, filtered: PRDiff, side: Literal["base", "head"]
) -> dict[str, OmissionReason]:
    """Changed paths on ``side`` that a diff filter removed before collection."""

    def side_paths(diff: PRDiff) -> set[str]:
        paths: set[str] = set()
        for changed in diff.files:
            if side == "head" and changed.status == "deleted":
                continue
            if side == "base" and changed.status == "added":
                continue
            raw = changed.path if side == "head" else (changed.old_path or changed.path)
            paths.add(normalize_source_path(raw))
        return paths

    removed = side_paths(original) - side_paths(filtered)
    return {path: excluded_path_reason(path) for path in sorted(removed)}


# Changed scope -----------------------------------------------------------------------


@dataclass
class _FileStats:
    additions: int = 0
    deletions: int = 0
    binary: bool = False
    mode_changed: bool = False
    seen: bool = False


def _git_header_paths(line: str) -> tuple[str | None, str | None]:
    parts = line.rstrip("\n").split(" ")
    if len(parts) < 4:
        return None, None

    def strip(value: str) -> str | None:
        for prefix in ("a/", "b/", "src://", "dst://"):
            if value.startswith(prefix):
                value = value[len(prefix) :]
                break
        return normalize_source_path(value) if value else None

    return strip(parts[2]), strip(parts[3])


def _parse_diff_stats(text: str) -> dict[str, _FileStats]:
    stats: dict[str, _FileStats] = {}
    current: _FileStats | None = None
    old_remaining = new_remaining = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            _old, new = _git_header_paths(line)
            current = stats.setdefault(new, _FileStats()) if new else None
            if current is not None:
                current.seen = True
            old_remaining = new_remaining = 0
            continue
        if current is None:
            continue
        if old_remaining or new_remaining:
            if line.startswith("+"):
                current.additions += 1
                new_remaining -= 1
            elif line.startswith("-"):
                current.deletions += 1
                old_remaining -= 1
            elif line.startswith("\\"):
                continue
            else:
                old_remaining -= 1
                new_remaining -= 1
            old_remaining = max(old_remaining, 0)
            new_remaining = max(new_remaining, 0)
            continue
        hunk = _HUNK.match(line)
        if hunk:
            old_remaining = int(hunk.group(1)) if hunk.group(1) is not None else 1
            new_remaining = int(hunk.group(2)) if hunk.group(2) is not None else 1
        elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            current.binary = True
        elif line.startswith("old mode ") or line.startswith("new mode "):
            current.mode_changed = True
    return stats


def build_changed_scope(diff: PRDiff, *, truncated: bool = False) -> ChangedScope:
    """Per-file additions and deletions for every changed file, sorted by path.

    ``truncated`` is set when the provider capped the compare, when a text change has no
    section in the diff text, or when the file list exceeds the coverage bound.
    """

    stats = _parse_diff_stats(diff.text)
    files: dict[str, ChangedFile] = {}
    for changed in diff.files:
        path = normalize_source_path(changed.path)
        previous = None
        if changed.old_path and changed.status in {"renamed", "copied"}:
            previous = normalize_source_path(changed.old_path)
        item = stats.get(path, _FileStats())
        if not item.seen and diff.text.strip():
            truncated = True
        kind = changed.status
        if kind == "modified" and item.mode_changed and not (item.additions or item.deletions):
            kind = "mode_changed"
        files[path] = ChangedFile(
            path=path,
            previous_path=previous,
            change=kind,
            additions=item.additions,
            deletions=item.deletions,
            binary=item.binary,
        )
    ordered = [files[path] for path in sorted(files)]
    if len(ordered) > MAX_COVERAGE_PATHS:
        ordered = ordered[:MAX_COVERAGE_PATHS]
        truncated = True
    return ChangedScope(
        files=tuple(ordered),
        total_additions=sum(item.additions for item in ordered),
        total_deletions=sum(item.deletions for item in ordered),
        truncated=truncated,
    )


# Unresolved imports and reverse edges -------------------------------------------------


def _repository_tops(repository_paths: Iterable[str]) -> set[str]:
    tops: set[str] = set()
    for raw in repository_paths:
        parts = PurePosixPath(raw).parts
        if not parts:
            continue
        tops.add(parts[0])
        if len(parts) == 1 and parts[0].endswith(".py"):
            tops.add(parts[0][:-3])
    return tops


def _sample(path: str, module: str) -> str:
    return f"{path}: {module}"[:_SAMPLE_CHARS]


def _python_unresolved(
    path: str, source: str, collected: set[str], tops: set[str]
) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    unresolved: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            specs = [(alias.name, 0, ()) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            specs = [(node.module, node.level, tuple(alias.name for alias in node.names))]
        else:
            continue
        for module, level, names in specs:
            label = ("." * level) + (module or "")
            if not level and (not module or module.split(".")[0] not in tops):
                continue  # third-party or standard library
            candidates = _python_module_candidates(path, module, level, names)
            if not candidates & collected:
                unresolved.append(_sample(path, label))
    return unresolved


def _javascript_unresolved(path: str, source: str, collected: set[str]) -> list[str]:
    parent = PurePosixPath(path).parent
    unresolved: list[str] = []
    for module in _JS_IMPORT.findall(source):
        if PurePosixPath(module).suffix.lower() in _NON_CODE_IMPORT_SUFFIXES:
            continue
        module_path = _resolve_parts(parent, module.split("/"))
        if module_path is None:
            unresolved.append(_sample(path, module))
            continue
        raw = str(module_path)
        candidates = {raw}
        for suffix in (".js", ".jsx", ".ts", ".tsx"):
            candidates.add(f"{raw}{suffix}")
            candidates.add(str(module_path / f"index{suffix}"))
        if not candidates & collected:
            unresolved.append(_sample(path, module))
    return unresolved


def unresolved_imports(
    sources: Mapping[str, str], repository_paths: Iterable[str]
) -> tuple[str, ...]:
    """Repository-local imports in collected code that the snapshot cannot resolve.

    Python absolute imports count only when their top-level package exists at the
    repository root; JavaScript/TypeScript counts relative specifiers. Sorted.
    """

    collected = {normalize_source_path(path) for path in sources}
    tops = _repository_tops(repository_paths)
    found: list[str] = []
    for raw_path, source in sources.items():
        path = normalize_source_path(raw_path)
        if path.endswith(".py"):
            found.extend(_python_unresolved(path, source, collected, tops))
        elif path.endswith((".js", ".jsx", ".ts", ".tsx")):
            found.extend(_javascript_unresolved(path, source, collected))
    return tuple(sorted(found))


def reverse_edge_coverage(sources: Mapping[str, str], diff_text: str) -> ReverseEdgeCoverage:
    """How many changed symbols have resolved in-snapshot callers."""

    code = {path: source for path, source in sources.items() if is_source_path(path)}
    graph = GraphIndexer().index(code)
    seeds = map_changed_ranges(graph, extract_changed_ranges(diff_text))
    changed_symbols = [
        node_id
        for node_id in seeds
        if (node := graph.get_node(node_id)) is not None and node.kind != "file"
    ]
    with_callers = 0
    caller_edges = 0
    for node_id in changed_symbols:
        incoming = graph.iter_edges(node_id, direction="incoming", kinds=("call",))
        caller_edges += len(incoming)
        with_callers += bool(incoming)
    return ReverseEdgeCoverage(
        changed_symbols=len(changed_symbols),
        symbols_with_resolved_callers=with_callers,
        caller_edges=caller_edges,
    )


# Assembly -----------------------------------------------------------------------------


def _merge_omissions(
    collections: Sequence[SourceCollection],
    excluded: Mapping[str, OmissionReason],
    provider: ProviderTruncation,
    collected: set[str],
) -> dict[str, OmissionReason]:
    merged: dict[str, OmissionReason] = {}

    def add(path: str, reason: OmissionReason) -> None:
        path = normalize_source_path(path)
        if path in collected:
            return
        current = merged.get(path)
        if current is None or _REASON_PRIORITY[reason] < _REASON_PRIORITY[current]:
            merged[path] = reason

    for collection in collections:
        for path, reason in collection.omitted.items():
            add(path, reason)
    for path, reason in excluded.items():
        add(path, reason)
    for path in provider.omitted_paths:
        add(path, "provider_truncated")
    return merged


def build_snapshot_coverage(
    *,
    collections: Sequence[SourceCollection],
    sources: Mapping[str, str],
    repository_paths: Iterable[str],
    excluded: Mapping[str, OmissionReason] | None = None,
    diff_text: str | None = None,
    provider: ProviderTruncation = NO_PROVIDER_TRUNCATION,
    changed_scope: ChangedScope | None = None,
) -> SnapshotCoverage:
    """Assemble one snapshot's coverage from its collections and final sources.

    ``sources`` is the snapshot actually persisted (code plus changed documents);
    ``excluded`` names changed paths a diff filter removed before collection;
    ``diff_text``, when given, computes reverse-edge coverage for the changed lines.
    """

    repository = tuple(repository_paths)
    collected = {normalize_source_path(path) for path in sources}
    omitted = _merge_omissions(collections, excluded or {}, provider, collected)
    provider_tree_truncated = provider.tree_truncated
    budget = MAX_COVERAGE_PATHS - len(collected)
    if len(omitted) > budget:
        # Keep the most specific reasons; the rest is reported as provider truncation of
        # the coverage itself rather than silently dropped.
        ranked = sorted(omitted.items(), key=lambda item: (_REASON_PRIORITY[item[1]], item[0]))
        omitted = dict(ranked[: max(budget, 0)])
        provider_tree_truncated = True
    unsupported = sorted(
        {
            language_label(path)
            for path, reason in omitted.items()
            if reason == "unsupported_language"
            and PurePosixPath(path).suffix.lower() in _LANGUAGE_BY_SUFFIX
        }
    )
    unresolved = unresolved_imports(
        {path: source for path, source in sources.items() if is_source_path(path)},
        repository,
    )
    return SnapshotCoverage(
        requested_paths=len(collected) + len(omitted),
        collected_paths=tuple(sorted(collected)),
        omitted_paths=tuple(
            OmittedPath(path=path, reason=reason) for path, reason in sorted(omitted.items())
        ),
        unsupported_languages=tuple(unsupported),
        unresolved_imports=len(unresolved),
        unresolved_import_samples=unresolved[:MAX_UNRESOLVED_SAMPLES],
        reverse_edges=None if diff_text is None else reverse_edge_coverage(sources, diff_text),
        file_limit_reached=any(c.limit_reached for c in collections)
        or any(reason == "limit" for reason in omitted.values()),
        provider_tree_truncated=provider_tree_truncated,
        provider_compare_truncated=provider.compare_truncated,
        changed_scope=changed_scope,
    )


def coverage_summary(coverage: SnapshotCoverage) -> dict[str, object]:
    """Path-free, event-safe summary of one coverage record."""

    by_reason: dict[str, int] = {}
    for item in coverage.omitted_paths:
        by_reason[item.reason] = by_reason.get(item.reason, 0) + 1
    summary: dict[str, object] = {
        "digest": coverage.digest,
        "partial": coverage.partial,
        "requested_paths": coverage.requested_paths,
        "collected_paths": len(coverage.collected_paths),
        "omitted_paths": len(coverage.omitted_paths),
        "omitted_by_reason": dict(sorted(by_reason.items())),
        "unsupported_languages": list(coverage.unsupported_languages),
        "unresolved_imports": coverage.unresolved_imports,
        "file_limit_reached": coverage.file_limit_reached,
        "provider_tree_truncated": coverage.provider_tree_truncated,
        "provider_compare_truncated": coverage.provider_compare_truncated,
    }
    if coverage.reverse_edges is not None:
        summary["reverse_edges"] = coverage.reverse_edges.model_dump(mode="json")
    if coverage.changed_scope is not None:
        summary["changed_scope"] = {
            "files": len(coverage.changed_scope.files),
            "total_additions": coverage.changed_scope.total_additions,
            "total_deletions": coverage.changed_scope.total_deletions,
            "truncated": coverage.changed_scope.truncated,
        }
    return summary


__all__ = [
    "MAX_UNRESOLVED_SAMPLES",
    "NO_PROVIDER_TRUNCATION",
    "CoverageSink",
    "ProviderTruncation",
    "build_changed_scope",
    "build_snapshot_coverage",
    "coverage_summary",
    "excluded_changed_paths",
    "excluded_path_reason",
    "language_label",
    "reverse_edge_coverage",
    "unresolved_imports",
]
