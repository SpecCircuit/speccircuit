"""Deterministic removal of non-reviewable files from a PR diff.

Large PRs frequently carry payloads that dominate the review budget while holding
no reviewable logic. Two kinds are dropped here from both the changed-file list
and the unified diff text, before either is persisted or shown to a model:

* *Added* binary assets (icon sets, sprites). A *modified* asset is kept: an edit
  to an existing icon is a real, reviewable change.
* Data documents -- ``.json`` and its line-delimited variants -- at any status.
  Generated fixtures, example documents, and lockfiles are data, not code, and a
  single one can outweigh every source file in the diff combined.

Configuration written in JSON is the exception: ``package.json`` and its peers
change behavior even though the format is data, so a named allowlist is kept.

Every rule is a pure function of ``ChangedFile.status`` and the path -- no model
judgement -- so the exclusion is reproducible and auditable.
"""

from __future__ import annotations

from collections import Counter
from pathlib import PurePosixPath

from speccircuit_core.graph import normalize_source_path
from speccircuit_core.models import PRDiff

ASSET_SUFFIXES = frozenset(
    {".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".avif"}
)

DATA_SUFFIXES = frozenset({".json", ".jsonl", ".ndjson"})

# JSON that configures a build, a runtime, or a toolchain: a change here can change
# behavior, so it stays in the diff. Lockfiles are deliberately absent -- they are
# generated, enormous, and never reviewed line by line.
REVIEWABLE_JSON_NAMES = frozenset(
    {
        ".eslintrc.json",
        "angular.json",
        "app.json",
        "biome.json",
        "composer.json",
        "deno.json",
        "firebase.json",
        "jsconfig.json",
        "lerna.json",
        "manifest.json",
        "nest-cli.json",
        "nx.json",
        "package.json",
        "pyrightconfig.json",
        "renovate.json",
        "serverless.json",
        "tsconfig.json",
        "turbo.json",
        "vercel.json",
    }
)

EXCLUDED_ADDED_ASSET = "added_asset"
EXCLUDED_DATA_DOCUMENT = "data_document"
EXCLUDED_UNSUPPORTED_SOURCE = "unsupported_source"


def _is_reviewable_json(name: str) -> bool:
    """Return whether a JSON file name denotes configuration rather than data."""

    if name in REVIEWABLE_JSON_NAMES:
        return True
    # A JSON Schema states what a document is allowed to contain, so tightening or
    # relaxing one changes what the system accepts -- a behavior change, not data.
    if name.endswith(".schema.json"):
        return True
    # tsconfig.build.json, tsconfig.spec.json, and the rest of the split-config idiom.
    return name.startswith("tsconfig.") and name.endswith(".json")


def _exclusion_reason(path: str, status: str) -> str | None:
    """Return why ``path`` is not reviewable, or ``None`` to keep it."""

    pure = PurePosixPath(path)
    suffix = pure.suffix.lower()
    if status == "added" and suffix in ASSET_SUFFIXES:
        return EXCLUDED_ADDED_ASSET
    if suffix in DATA_SUFFIXES and not _is_reviewable_json(pure.name):
        return EXCLUDED_DATA_DOCUMENT
    return None


def _diff_git_path(header: str) -> str | None:
    """Return the normalized target path named by a ``diff --git`` header line."""

    parts = header.split(" ")
    if len(parts) < 4:
        return None
    target = parts[3].strip()
    for prefix in ("b/", "a/", "dst://", "src://"):
        if target.startswith(prefix):
            target = target[len(prefix) :]
            break
    if not target:
        return None
    return normalize_source_path(target)


def _strip_excluded_hunks(text: str, excluded: frozenset[str]) -> str:
    """Drop every ``diff --git`` section whose target path is excluded."""

    if not text or not excluded:
        return text
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    skipping = False
    for line in lines:
        if line.startswith("diff --git "):
            path = _diff_git_path(line.rstrip("\n"))
            skipping = path is not None and path in excluded
        if not skipping:
            kept.append(line)
    return "".join(kept)


class DiffFilterResult:
    """A filtered diff plus a transparent record of what was removed."""

    __slots__ = ("diff", "excluded_by_reason", "excluded_by_suffix", "excluded_count")

    def __init__(
        self,
        diff: PRDiff,
        excluded_count: int,
        excluded_by_suffix: dict[str, int],
        excluded_by_reason: dict[str, int] | None = None,
    ) -> None:
        self.diff = diff
        self.excluded_count = excluded_count
        self.excluded_by_suffix = excluded_by_suffix
        self.excluded_by_reason = excluded_by_reason or {}


def filter_to_source_suffixes(
    diff: PRDiff, suffixes: frozenset[str]
) -> DiffFilterResult:
    """Keep only source suffixes, removing other files from list and unified text."""

    normalized_suffixes = frozenset(suffix.casefold() for suffix in suffixes)
    excluded_paths: set[str] = set()
    suffix_counts: Counter[str] = Counter()
    kept_files = []
    for changed in diff.files:
        suffix = PurePosixPath(changed.path).suffix.casefold()
        if suffix in normalized_suffixes:
            kept_files.append(changed)
            continue
        excluded_paths.add(normalize_source_path(changed.path))
        suffix_counts[suffix] += 1

    if not excluded_paths:
        return DiffFilterResult(diff, 0, {}, {})
    return DiffFilterResult(
        PRDiff(
            text=_strip_excluded_hunks(diff.text, frozenset(excluded_paths)),
            files=tuple(kept_files),
        ),
        len(excluded_paths),
        dict(sorted(suffix_counts.items())),
        {EXCLUDED_UNSUPPORTED_SOURCE: len(excluded_paths)},
    )


def filter_non_reviewable_files(diff: PRDiff) -> DiffFilterResult:
    """Return ``diff`` without added assets or data documents in its list or text."""

    excluded_paths: set[str] = set()
    suffix_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    kept_files = []
    for changed in diff.files:
        reason = _exclusion_reason(changed.path, changed.status)
        if reason is None:
            kept_files.append(changed)
            continue
        excluded_paths.add(normalize_source_path(changed.path))
        suffix_counts[PurePosixPath(changed.path).suffix.lower()] += 1
        reason_counts[reason] += 1

    if not excluded_paths:
        return DiffFilterResult(diff, 0, {}, {})

    filtered_text = _strip_excluded_hunks(diff.text, frozenset(excluded_paths))
    filtered = PRDiff(text=filtered_text, files=tuple(kept_files))
    return DiffFilterResult(
        filtered,
        len(excluded_paths),
        dict(sorted(suffix_counts.items())),
        dict(sorted(reason_counts.items())),
    )


# The flow and its tests referred to this filter by its original, narrower name.
filter_added_assets = filter_non_reviewable_files
