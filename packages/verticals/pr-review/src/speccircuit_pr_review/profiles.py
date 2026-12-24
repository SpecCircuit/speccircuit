"""Review profiles: how a team or a repository wants its pull requests reviewed.

A profile is a TOML file in the operator's profiles directory. It names the repositories
it applies to (``match``), can build on another profile (``extends``), and tunes the
review: a depth preset and explicit budget overrides, the repository's vocabulary for
lens selection, lens toggles and team-authored lenses, reporting filters, and static
screens. Profiles live with the operator, not in the reviewed repository, so a team that
has not adopted the orchestrator needs no file in its repository.

A repository may still carry ``.speccircuit/review.toml``. It is read from the target branch,
never the pull request's head, so a change cannot weaken its own review, and the
selected profile's ``repo_file`` mode decides how much it may change: ``ignore`` it,
``merge`` its additions (vocabulary, lenses switched on, custom lenses) without letting
it lower anything, or ``prefer`` it over the profile. With no operator profile at all
the repository's file is preferred.

A run resolves its profile once, in the first step, and records the result with a
content hash, so a resumed or re-run step reviews with the same profile.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from speccircuit_core.runtime.schemas import ReviewFinding, ReviewResult

from .config import PrReviewConfig
from .conventions import glob_matches

REPO_PROFILE_PATH = ".speccircuit/review.toml"
BUILTIN_PROFILE_NAME = "builtin"
DEFAULT_PROFILE_NAME = "default"
REPO_FILE_MODES = ("ignore", "merge", "prefer")
LENS_MODES = ("auto", "on", "off")
BUILTIN_LENSES = (
    "react_async_state",
    "ui_interaction_a11y",
    "i18n",
    "trust_boundary",
    "access_gating",
    "transformation_semantics",
    "regex",
    "data_contract",
    "design_fit",
    "test_quality",
    "untested_behavior",
    "conventions",
)
# Depth presets set review budgets together; a profile's [review] table overrides any one.
DEPTH_PRESETS: Mapping[str, Mapping[str, int | float]] = {
    "fast": {
        "tool_call_budget": 40,
        "max_turns": 48,
        "refutation_rounds": 0,
        "challenge_reserve_fraction": 0.0,
        "challenge_reserve_min": 0,
        "repeated_result_limit": 2,
    },
    "balanced": {
        "tool_call_budget": 100,
        "max_turns": 64,
        "refutation_rounds": 1,
        "challenge_reserve_fraction": 0.3,
        "challenge_reserve_min": 10,
        "repeated_result_limit": 3,
    },
    "thorough": {
        "tool_call_budget": 150,
        "max_turns": 100,
        "refutation_rounds": 2,
        "challenge_reserve_fraction": 0.4,
        "challenge_reserve_min": 15,
        "repeated_result_limit": 3,
        "strong_unit_min_changed_lines": 400,
    },
}
REVIEW_KEYS = frozenset(
    {
        "tool_call_budget",
        "max_turns",
        "refutation_rounds",
        "challenge_reserve_fraction",
        "challenge_reserve_min",
        "repeated_result_limit",
        "max_unit_changed_lines",
        "max_review_units",
        "strong_unit_min_changed_lines",
        "require_file_verdicts",
    }
)
SEVERITIES = ("info", "low", "medium", "high", "critical")
_TOP_KEYS = frozenset(
    {
        "name",
        "description",
        "match",
        "extends",
        "repo_file",
        "depth",
        "review",
        "vocabulary",
        "lenses",
        "reporting",
        "screens",
    }
)
_VOCABULARY_KEYS = ("translation_calls", "catalogs", "tests", "skip", "shared_components")
_REPORTING_KEYS = frozenset(
    {
        "min_severity",
        "min_confidence",
        "suppress_categories",
        "max_findings",
        "withhold_unanchored",
        "withhold_unsupported",
    }
)
_SCREEN_KEYS = frozenset({"regex", "left_behind"})
_CUSTOM_KEYS = frozenset({"name", "file", "text", "paths", "added", "removed"})
# Keys a repository file can never set: they choose which profile applies and how much
# the repository itself may change.
_OPERATOR_ONLY_KEYS = frozenset({"name", "match", "extends", "repo_file"})
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LENS_NAME = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_CALL_NAME = re.compile(r"^[A-Za-z_$][\w$]*(?:\.(?:[A-Za-z_$][\w$]*|\*))*$")
_MAX_LENS_CHARS = 20_000


class ReviewProfileError(ValueError):
    """A profile could not be loaded or resolved; the message names the file and key."""


@dataclass(frozen=True, slots=True)
class Vocabulary:
    """What this repository calls things, so lens selection reads it correctly."""

    translation_calls: tuple[str, ...] = ()
    catalogs: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    skip: tuple[str, ...] = ()
    shared_components: tuple[str, ...] = ()

    def skips(self, path: str) -> bool:
        return any(glob_matches(pattern, path) for pattern in self.skip)

    def is_catalog(self, path: str) -> bool:
        return any(glob_matches(pattern, path) for pattern in self.catalogs)

    def is_test(self, path: str) -> bool:
        return any(glob_matches(pattern, path) for pattern in self.tests)

    def is_shared(self, path: str) -> bool:
        return any(glob_matches(pattern, path) for pattern in self.shared_components)

    def translation_signal(self) -> re.Pattern[str] | None:
        """A call to any of the repository's translation functions, or None."""

        if not self.translation_calls:
            return None
        names = [
            r"\.".join(
                r"[A-Za-z_$][\w$]*" if part == "*" else re.escape(part) for part in call.split(".")
            )
            for call in self.translation_calls
        ]
        return re.compile(r"(?<![\w$.])(?:" + "|".join(names) + r")\s*\(")


@dataclass(frozen=True, slots=True)
class CustomLens:
    """A team-authored checklist and the changes that attach it.

    It attaches to a unit when a scoped path matches ``paths`` (any path when empty), and
    an added line matches one of ``added`` or a removed line one of ``removed``; with no
    line patterns, the path match alone attaches it.
    """

    name: str
    text: str
    paths: tuple[str, ...] = ()
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Reporting:
    min_severity: str = "info"
    min_confidence: float = 0.0
    suppress_categories: tuple[str, ...] = ()
    max_findings: int | None = None
    # Product-code validation (speccircuit_pr_review.validation): off keeps such findings
    # in the reported list, with their citation statuses still marked.
    withhold_unanchored: bool = True
    withhold_unsupported: bool = True

    def apply(self, result: ReviewResult) -> ReviewResult:
        """Drop findings below the thresholds or in suppressed categories, then cap."""

        floor = SEVERITIES.index(self.min_severity)
        kept: list[ReviewFinding] = [
            finding
            for finding in result.findings
            if SEVERITIES.index(finding.severity) >= floor
            and (finding.confidence is None or finding.confidence >= self.min_confidence)
            and finding.category not in self.suppress_categories
        ]
        if self.max_findings is not None and len(kept) > self.max_findings:
            # Keep the most severe; ties keep their original order.
            ranked = sorted(
                range(len(kept)), key=lambda index: -SEVERITIES.index(kept[index].severity)
            )
            chosen = sorted(ranked[: self.max_findings])
            kept = [kept[index] for index in chosen]
        if len(kept) == len(result.findings):
            return result
        return result.model_copy(update={"findings": tuple(kept)})


@dataclass(frozen=True, slots=True)
class ReviewProfile:
    """The settings one run reviews with, after extends and the repository file."""

    name: str = BUILTIN_PROFILE_NAME
    sources: tuple[str, ...] = ()
    repo_file: str = "prefer"
    depth: str | None = None
    review: Mapping[str, int | float | bool] = field(default_factory=dict)
    vocabulary: Vocabulary = field(default_factory=Vocabulary)
    lenses: Mapping[str, str] = field(default_factory=dict)
    custom_lenses: tuple[CustomLens, ...] = ()
    reporting: Reporting = field(default_factory=Reporting)
    regex_screen: bool = True
    left_behind_screen: bool = True

    def config_for(self, base: PrReviewConfig) -> PrReviewConfig:
        """The review configuration with this profile's depth and overrides applied."""

        values: dict[str, Any] = dict(DEPTH_PRESETS.get(self.depth or "", {}))
        values.update(self.review)
        return replace(base, **values) if values else base

    def lens_mode(self, name: str) -> str:
        return self.lenses.get(name, "auto")

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "sources": list(self.sources),
            "repo_file": self.repo_file,
            "depth": self.depth,
            "review": dict(self.review),
            "vocabulary": {key: list(getattr(self.vocabulary, key)) for key in _VOCABULARY_KEYS},
            "lenses": dict(self.lenses),
            "custom_lenses": [
                {
                    "name": lens.name,
                    "text": lens.text,
                    "paths": list(lens.paths),
                    "added": list(lens.added),
                    "removed": list(lens.removed),
                }
                for lens in self.custom_lenses
            ],
            "reporting": {
                "min_severity": self.reporting.min_severity,
                "min_confidence": self.reporting.min_confidence,
                "suppress_categories": list(self.reporting.suppress_categories),
                "max_findings": self.reporting.max_findings,
                # Only when changed, so profiles written before these keys keep their hash.
                **{
                    key: False
                    for key in ("withhold_unanchored", "withhold_unsupported")
                    if not getattr(self.reporting, key)
                },
            },
            "screens": {
                "regex": self.regex_screen,
                **({} if self.left_behind_screen else {"left_behind": False}),
            },
        }

    @property
    def sha(self) -> str:
        canonical = json.dumps(self.to_json(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def summary(self) -> dict[str, Any]:
        """What a run page shows: which profile, which version, from where."""

        return {
            "name": self.name,
            "sha": self.sha,
            "sources": list(self.sources),
            "depth": self.depth,
            "repo_file": self.repo_file,
        }

    @classmethod
    def from_json(cls, value: Mapping[str, Any]) -> ReviewProfile:
        """Rebuild the profile a run recorded with ``to_json``."""

        data = {
            **value,
            "lenses": {**(value.get("lenses") or {}), "custom": value.get("custom_lenses", [])},
        }
        return _build(data, str(value["name"]), value.get("sources", ()))


def repository_key(pr_url: str, repository: str) -> str:
    """``host/project/repo``: what a profile's ``match`` patterns are compared with."""

    host = (urlparse(pr_url).hostname or "").lower()
    return f"{host}/{repository.strip('/')}" if host else repository.strip("/")


@dataclass(frozen=True, slots=True)
class _Document:
    name: str
    origin: str
    data: Mapping[str, Any]
    # Reads a custom lens file named relative to this document, or None if absent.
    read: Callable[[str], str | None]


def _string_list(value: Any, where: str) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ReviewProfileError(f"{where} must be a list of non-empty strings")
    return tuple(value)


def _validate(document: _Document) -> None:
    data, origin = document.data, document.origin
    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise ReviewProfileError(f"{origin}: unknown keys {sorted(unknown)}")
    if "match" in data:
        _string_list(data["match"], f"{origin}: match")
    if "extends" in data and not (
        isinstance(data["extends"], str) and _NAME.fullmatch(data["extends"])
    ):
        raise ReviewProfileError(f"{origin}: extends must name a profile")
    if "repo_file" in data and data["repo_file"] not in REPO_FILE_MODES:
        raise ReviewProfileError(f"{origin}: repo_file must be one of {list(REPO_FILE_MODES)}")
    if "depth" in data and data["depth"] not in DEPTH_PRESETS:
        raise ReviewProfileError(f"{origin}: depth must be one of {sorted(DEPTH_PRESETS)}")
    review = data.get("review", {})
    if not isinstance(review, dict) or set(review) - REVIEW_KEYS:
        raise ReviewProfileError(f"{origin}: [review] accepts only {sorted(REVIEW_KEYS)}")
    vocabulary = data.get("vocabulary", {})
    if not isinstance(vocabulary, dict) or set(vocabulary) - set(_VOCABULARY_KEYS):
        raise ReviewProfileError(f"{origin}: [vocabulary] accepts only {list(_VOCABULARY_KEYS)}")
    for key, value in vocabulary.items():
        items = _string_list(value, f"{origin}: vocabulary.{key}")
        if key == "translation_calls":
            for call in items:
                if not _CALL_NAME.fullmatch(call):
                    raise ReviewProfileError(
                        f"{origin}: vocabulary.translation_calls entry {call!r} must be a "
                        "dotted name, optionally ending in .*"
                    )
    lenses = data.get("lenses", {})
    if not isinstance(lenses, dict):
        raise ReviewProfileError(f"{origin}: [lenses] must be a table")
    for name, mode in lenses.items():
        if name == "custom":
            continue
        if name not in BUILTIN_LENSES:
            raise ReviewProfileError(
                f"{origin}: lenses.{name} is not a built-in lens; add it under [[lenses.custom]]"
            )
        if mode not in LENS_MODES:
            raise ReviewProfileError(f"{origin}: lenses.{name} must be one of {list(LENS_MODES)}")
    custom = lenses.get("custom", [])
    if not isinstance(custom, list):
        raise ReviewProfileError(f"{origin}: [[lenses.custom]] must be an array of tables")
    for entry in custom:
        if not isinstance(entry, dict) or set(entry) - _CUSTOM_KEYS:
            raise ReviewProfileError(
                f"{origin}: each [[lenses.custom]] accepts only {sorted(_CUSTOM_KEYS)}"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not _LENS_NAME.fullmatch(name):
            raise ReviewProfileError(
                f"{origin}: a custom lens name must be lower_snake_case, got {name!r}"
            )
        if name in BUILTIN_LENSES:
            raise ReviewProfileError(f"{origin}: custom lens {name} shadows a built-in lens")
        if ("file" in entry) == ("text" in entry):
            raise ReviewProfileError(
                f"{origin}: custom lens {name} needs exactly one of file or text"
            )
        for key in ("paths", "added", "removed"):
            if key not in entry:
                continue
            patterns = _string_list(entry[key], f"{origin}: {name}.{key}")
            if key == "paths":
                continue
            for pattern in patterns:
                try:
                    re.compile(pattern)
                except re.error as error:
                    raise ReviewProfileError(
                        f"{origin}: {name}.{key} pattern {pattern!r}: {error}"
                    ) from error
    reporting = data.get("reporting", {})
    if not isinstance(reporting, dict) or set(reporting) - _REPORTING_KEYS:
        raise ReviewProfileError(f"{origin}: [reporting] accepts only {sorted(_REPORTING_KEYS)}")
    if "min_severity" in reporting and reporting["min_severity"] not in SEVERITIES:
        raise ReviewProfileError(
            f"{origin}: reporting.min_severity must be one of {list(SEVERITIES)}"
        )
    confidence = reporting.get("min_confidence", 0.0)
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, int | float)
        or not (0 <= confidence <= 1)
    ):
        raise ReviewProfileError(f"{origin}: reporting.min_confidence must be between 0 and 1")
    cap = reporting.get("max_findings")
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 1):
        raise ReviewProfileError(f"{origin}: reporting.max_findings must be a positive integer")
    if "suppress_categories" in reporting:
        _string_list(reporting["suppress_categories"], f"{origin}: reporting.suppress_categories")
    for key in ("withhold_unanchored", "withhold_unsupported"):
        if key in reporting and not isinstance(reporting[key], bool):
            raise ReviewProfileError(f"{origin}: reporting.{key} must be true or false")
    screens = data.get("screens", {})
    if (
        not isinstance(screens, dict)
        or set(screens) - _SCREEN_KEYS
        or not all(isinstance(value, bool) for value in screens.values())
    ):
        raise ReviewProfileError(
            f"{origin}: [screens] accepts only regex and left_behind = true/false"
        )


def _parse(text: str, origin: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ReviewProfileError(f"{origin}: {error}") from error


def load_profiles(directory: Path | None) -> dict[str, _Document]:
    """Every ``*.toml`` profile in ``directory``, by name; an absent directory has none."""

    if directory is None or not directory.is_dir():
        return {}
    documents: dict[str, _Document] = {}
    for path in sorted(directory.glob("*.toml")):
        data = _parse(path.read_text(encoding="utf-8"), path.name)
        name = data.get("name", path.stem)
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ReviewProfileError(f"{path.name}: name must be a short identifier")
        if name in documents:
            raise ReviewProfileError(
                f"{path.name}: profile {name} is also defined in {documents[name].origin}"
            )
        root = directory.resolve()

        def read(relative: str, *, root: Path = root) -> str | None:
            target = (root / relative).resolve()
            if not target.is_relative_to(root):
                raise ReviewProfileError(f"custom lens file {relative} is outside {root}")
            return target.read_text(encoding="utf-8") if target.is_file() else None

        document = _Document(name, path.name, data, read)
        _validate(document)
        documents[name] = document
    return documents


def _specificity(pattern: str) -> tuple[int, int]:
    exact = not any(char in pattern for char in "*?[{")
    return (1 if exact else 0, sum(char not in "*?[]{}," for char in pattern))


def select_profile(documents: Mapping[str, _Document], key: str) -> _Document | None:
    """The profile whose ``match`` names this repository most specifically."""

    best: list[tuple[tuple[int, int], _Document]] = []
    for document in documents.values():
        scores = (
            [
                _specificity(pattern)
                for pattern in _string_list(document.data.get("match", []), document.origin)
                if glob_matches(pattern.lower(), key.lower())
            ]
            if document.data.get("match")
            else []
        )
        if scores:
            best.append((max(scores), document))
    if not best:
        return documents.get(DEFAULT_PROFILE_NAME)
    best.sort(key=lambda item: item[0], reverse=True)
    if len(best) > 1 and best[0][0] == best[1][0]:
        raise ReviewProfileError(
            f"{key} matches {best[0][1].origin} and {best[1][1].origin} equally; make one "
            "match more specific"
        )
    return best[0][1]


def _merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _with_lens_text(entries: Iterable[Mapping[str, Any]], document: _Document) -> list[dict]:
    """Custom lens entries with their file read now, so the run records the text."""

    resolved = []
    for entry in entries:
        item = dict(entry)
        if "file" in item:
            text = document.read(item.pop("file"))
            if text is None:
                raise ReviewProfileError(
                    f"{document.origin}: custom lens {item['name']} file was not found"
                )
            item["text"] = text
        if len(item["text"]) > _MAX_LENS_CHARS:
            raise ReviewProfileError(
                f"{document.origin}: custom lens {item['name']} is over "
                f"{_MAX_LENS_CHARS} characters"
            )
        resolved.append(item)
    return resolved


def _flatten(
    document: _Document, documents: Mapping[str, _Document]
) -> tuple[dict[str, Any], list[str]]:
    chain: list[_Document] = []
    current: _Document | None = document
    while current is not None:
        if current in chain:
            raise ReviewProfileError(
                "extends cycle: " + " -> ".join(item.name for item in [*chain, current])
            )
        chain.append(current)
        parent = current.data.get("extends")
        if parent is None:
            current = None
        elif parent not in documents:
            raise ReviewProfileError(f"{current.origin}: extends unknown profile {parent}")
        else:
            current = documents[parent]
    data: dict[str, Any] = {}
    custom: list[dict] = []
    for item in reversed(chain):
        layer = dict(item.data)
        lenses = dict(layer.get("lenses", {}))
        # Custom lenses accumulate down the chain; a child redefines one by reusing its name.
        for entry in _with_lens_text(lenses.pop("custom", []), item):
            custom = [existing for existing in custom if existing["name"] != entry["name"]]
            custom.append(entry)
        layer["lenses"] = lenses
        data = _merge(data, layer)
    data.setdefault("lenses", {})["custom"] = custom
    return data, [item.origin for item in chain]


def _merge_repository(
    data: dict[str, Any], repo: Mapping[str, Any], mode: str, repo_document: _Document
) -> tuple[dict[str, Any], list[str]]:
    """Fold the repository's own file in under ``mode``; return what was ignored."""

    ignored = sorted(key for key in repo if key in _OPERATOR_ONLY_KEYS)
    repo = {key: value for key, value in repo.items() if key not in _OPERATOR_ONLY_KEYS}
    repo_lenses = dict(repo.get("lenses", {}))
    repo_custom = _with_lens_text(repo_lenses.pop("custom", []), repo_document)
    custom = list(data["lenses"].get("custom", []))
    for entry in repo_custom:
        if mode == "merge" and any(existing["name"] == entry["name"] for existing in custom):
            ignored.append(f"lenses.custom.{entry['name']}")
            continue
        custom = [existing for existing in custom if existing["name"] != entry["name"]]
        custom.append(entry)
    if mode == "prefer":
        merged = _merge(data, {**repo, "lenses": repo_lenses})
        merged["lenses"]["custom"] = custom
        return merged, ignored
    # merge: the repository may add, never take away or lower.
    merged = dict(data)
    vocabulary = dict(merged.get("vocabulary", {}))
    for key, values in repo.get("vocabulary", {}).items():
        vocabulary[key] = list(dict.fromkeys([*vocabulary.get(key, []), *values]))
    merged["vocabulary"] = vocabulary
    lenses = dict(merged["lenses"])
    for name, value in repo_lenses.items():
        if value == "on":
            lenses[name] = "on"
        else:
            ignored.append(f"lenses.{name}")
    lenses["custom"] = custom
    merged["lenses"] = lenses
    ignored.extend(key for key in ("depth", "review", "reporting", "screens") if key in repo)
    return merged, ignored


def _build(data: Mapping[str, Any], name: str, sources: Sequence[str]) -> ReviewProfile:
    reporting = data.get("reporting", {})
    vocabulary = data.get("vocabulary", {})
    lenses = data.get("lenses", {})
    return ReviewProfile(
        name=name,
        sources=tuple(sources),
        repo_file=str(data.get("repo_file", "merge")),
        depth=data.get("depth"),
        review=dict(data.get("review", {})),
        vocabulary=Vocabulary(**{key: tuple(vocabulary.get(key, ())) for key in _VOCABULARY_KEYS}),
        lenses={key: value for key, value in lenses.items() if key != "custom"},
        custom_lenses=tuple(
            CustomLens(
                name=entry["name"],
                text=entry["text"],
                paths=tuple(entry.get("paths", ())),
                added=tuple(entry.get("added", ())),
                removed=tuple(entry.get("removed", ())),
            )
            for entry in lenses.get("custom", [])
        ),
        reporting=Reporting(
            min_severity=str(reporting.get("min_severity", "info")),
            min_confidence=float(reporting.get("min_confidence", 0.0)),
            suppress_categories=tuple(reporting.get("suppress_categories", ())),
            max_findings=reporting.get("max_findings"),
            withhold_unanchored=bool(reporting.get("withhold_unanchored", True)),
            withhold_unsupported=bool(reporting.get("withhold_unsupported", True)),
        ),
        regex_screen=bool(data.get("screens", {}).get("regex", True)),
        left_behind_screen=bool(data.get("screens", {}).get("left_behind", True)),
    )


def resolve_profile(
    documents: Mapping[str, _Document],
    key: str,
    *,
    requested: str | None = None,
    read_repository_file: Callable[[str], str | None] | None = None,
    base: PrReviewConfig | None = None,
) -> tuple[ReviewProfile, list[str]]:
    """The profile a run reviews with, and notes on anything that was ignored.

    ``requested`` names a profile explicitly and must exist. Otherwise the most
    specific ``match`` wins, then a profile named ``default``, then the built-in one,
    which prefers the repository's own file. ``read_repository_file`` reads a path at
    the target revision. A repository file that cannot be parsed is ignored with a note
    rather than failing the run; an operator profile that cannot be parsed fails it.
    ``base``, when given, is the server configuration the depth must produce a valid
    configuration from.
    """

    notes: list[str] = []
    if requested:
        if requested not in documents:
            raise ReviewProfileError(f"requested review profile {requested} does not exist")
        document: _Document | None = documents[requested]
    else:
        document = select_profile(documents, key)
    if document is None:
        data: dict[str, Any] = {"repo_file": "prefer", "lenses": {"custom": []}}
        name, sources = BUILTIN_PROFILE_NAME, []
    else:
        data, sources = _flatten(document, documents)
        data.setdefault("repo_file", "merge")
        name = document.name
    mode = data["repo_file"]
    if mode != "ignore" and read_repository_file is not None:
        profile_path = REPO_PROFILE_PATH
        text = read_repository_file(profile_path)
        if text is not None:
            try:
                repo_data = _parse(text, profile_path)

                def read_lens(relative: str) -> str | None:
                    path = (Path(profile_path).parent / relative).as_posix()
                    if relative.startswith("/") or ".." in Path(relative).parts:
                        raise ReviewProfileError(
                            f"{profile_path}: custom lens file {relative} must stay "
                            f"inside {Path(profile_path).parent}/"
                        )
                    return read_repository_file(path)

                repo_document = _Document(
                    profile_path, profile_path, repo_data, read_lens
                )
                _validate(repo_document)
                data, ignored = _merge_repository(data, repo_data, mode, repo_document)
                sources.append(f"{profile_path} ({mode})")
                notes.extend(
                    f"{profile_path}: {item} ignored under repo_file={mode}"
                    for item in ignored
                )
            except ReviewProfileError as error:
                notes.append(f"{profile_path} ignored: {error}")
    profile = _build(data, name, sources)
    if base is not None:
        try:
            profile.config_for(base)
        except ValueError as error:
            raise ReviewProfileError(f"profile {name}: {error}") from error
    return profile, notes


__all__ = [
    "BUILTIN_LENSES",
    "BUILTIN_PROFILE_NAME",
    "DEPTH_PRESETS",
    "REPO_PROFILE_PATH",
    "CustomLens",
    "Reporting",
    "ReviewProfile",
    "ReviewProfileError",
    "Vocabulary",
    "load_profiles",
    "repository_key",
    "resolve_profile",
    "select_profile",
]
