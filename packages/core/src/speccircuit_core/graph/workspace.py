"""Resolve bare JavaScript/TypeScript import specifiers to repository workspace files.

A monorepo imports its own packages by name (``@scope/widget``), not by relative path,
so relative-only resolution stops at every package boundary. This resolver maps a bare
specifier to the in-repository package that declares that name in its ``package.json``,
or to a root ``tsconfig`` ``compilerOptions.paths`` alias. Anything that resolves to
neither (third-party dependencies) returns no candidates.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from pathlib import PurePosixPath
from typing import Any

from .paths import normalize_source_path

JS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_ENTRY_FIELDS = ("source", "module", "main", "types", "typings")
_EXPORT_CONDITIONS = ("source", "development", "import", "module", "default", "require", "types")
_ROOT_TSCONFIGS = ("tsconfig.base.json", "tsconfig.json")
_NON_ALNUM = re.compile(r"[^a-z0-9]")


def _squash(value: str) -> str:
    return _NON_ALNUM.sub("", value.casefold())


def strip_json_comments(text: str) -> str:
    """Drop ``//`` and ``/* */`` comments and trailing commas outside strings (JSONC)."""

    out: list[str] = []
    index = 0
    length = len(text)
    in_string = False
    while index < length:
        char = text[index]
        if in_string:
            out.append(char)
            if char == "\\" and index + 1 < length:
                out.append(text[index + 1])
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
        elif text.startswith("//", index):
            newline = text.find("\n", index)
            index = length if newline < 0 else newline
        elif text.startswith("/*", index):
            close = text.find("*/", index + 2)
            index = length if close < 0 else close + 2
        else:
            out.append(char)
            index += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _load_json(text: str | None) -> Mapping[str, Any] | None:
    if not text:
        return None
    try:
        value = json.loads(strip_json_comments(text))
    except ValueError:
        return None
    return value if isinstance(value, Mapping) else None


def split_package_specifier(specifier: str) -> tuple[str, str] | None:
    """Split ``@scope/name/sub/path`` into (``@scope/name``, ``sub/path``)."""

    if not specifier or specifier.startswith((".", "/")) or ":" in specifier:
        return None
    parts = specifier.split("/")
    if specifier.startswith("@"):
        if len(parts) < 2 or not parts[1]:
            return None
        return "/".join(parts[:2]), "/".join(parts[2:])
    return parts[0], "/".join(parts[1:])


def _export_target(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        for condition in _EXPORT_CONDITIONS:
            target = _export_target(value.get(condition))
            if target is not None:
                return target
    return None


def _source_variants(path: PurePosixPath) -> list[str]:
    """Candidate files for one import target: as written, with extensions, or as a dir.

    A package entry often names its build output (``dist/index.js``); the reviewed
    snapshot holds source, so the source-tree spellings are tried as well.
    """

    raw = str(path)
    stem = path.with_suffix("") if path.suffix in JS_EXTENSIONS else path
    variants = [raw, *(f"{stem}{suffix}" for suffix in JS_EXTENSIONS)]
    variants.extend(str(path / f"index{suffix}") for suffix in JS_EXTENSIONS)
    parts = stem.parts
    for build_dir in ("dist", "lib", "build", "esm", "cjs"):
        if build_dir in parts:
            at = parts.index(build_dir)
            for replacement in ("src", None):
                rebuilt = [*parts[:at], *([replacement] if replacement else []), *parts[at + 1 :]]
                if not rebuilt:
                    continue
                base = PurePosixPath(*rebuilt)
                variants.extend(f"{base}{suffix}" for suffix in JS_EXTENSIONS)
                variants.extend(str(base / f"index{suffix}") for suffix in JS_EXTENSIONS)
    return variants


class WorkspaceResolver:
    """Map bare specifiers onto in-repository workspace packages, reading lazily.

    Manifests are read on demand and only for package directories whose path contains
    the specifier's last name segment, exact directory-name matches first, so a typical
    resolution costs one manifest read and a third-party import costs almost none. A
    workspace package whose directory is unrelated to its name stays unresolved unless a
    root ``tsconfig`` ``paths`` alias names it. ``max_manifest_reads`` bounds the total.
    """

    def __init__(
        self,
        repository_paths: Iterable[str],
        read_text: Callable[[str], str | None],
        *,
        max_manifest_reads: int = 200,
    ) -> None:
        self._repository = {normalize_source_path(path) for path in repository_paths}
        self._read_text = read_text
        self._remaining_reads = max(0, max_manifest_reads)
        self._package_dirs = sorted(
            str(PurePosixPath(path).parent)
            for path in self._repository
            if PurePosixPath(path).name == "package.json"
            and "node_modules" not in PurePosixPath(path).parts
            and str(PurePosixPath(path).parent) != "."
        )
        self._manifests: dict[str, Mapping[str, Any] | None] = {}
        self._by_name: dict[str, str] = {}
        self._aliases: list[tuple[str, tuple[str, ...]]] | None = None
        self._resolved: dict[str, tuple[str, ...]] = {}

    @property
    def manifest_reads(self) -> int:
        return len(self._manifests)

    def _read(self, path: str) -> str | None:
        if path not in self._repository or self._remaining_reads <= 0:
            return None
        self._remaining_reads -= 1
        try:
            return self._read_text(path)
        except Exception:  # an unreadable manifest only narrows resolution
            return None

    def _manifest(self, package_dir: str) -> Mapping[str, Any] | None:
        if package_dir not in self._manifests:
            manifest = _load_json(self._read(f"{package_dir}/package.json"))
            self._manifests[package_dir] = manifest
            name = manifest.get("name") if manifest else None
            if isinstance(name, str) and name and name not in self._by_name:
                self._by_name[name] = package_dir
        return self._manifests[package_dir]

    def _package_dir(self, name: str) -> str | None:
        if name in self._by_name:
            return self._by_name[name]
        wanted = _squash(name.rsplit("/", 1)[-1])
        # Only directories whose path mentions the name are read: a third-party import
        # (react, lodash) must not trigger a read of every manifest in the repository.
        ranked = sorted(
            (
                directory
                for directory in self._package_dirs
                if directory not in self._manifests and wanted and wanted in _squash(directory)
            ),
            key=lambda directory: (
                _squash(PurePosixPath(directory).name) != wanted,
                directory,
            ),
        )
        for directory in ranked:
            self._manifest(directory)
            if name in self._by_name:
                return self._by_name[name]
            if self._remaining_reads <= 0:
                break
        return None

    def _tsconfig_aliases(self) -> list[tuple[str, tuple[str, ...]]]:
        if self._aliases is None:
            self._aliases = []
            for config_path in _ROOT_TSCONFIGS:
                config = _load_json(self._read(config_path))
                options = config.get("compilerOptions") if config else None
                paths = options.get("paths") if isinstance(options, Mapping) else None
                if not isinstance(paths, Mapping):
                    continue
                base_url = options.get("baseUrl") if isinstance(options, Mapping) else None
                base = PurePosixPath(base_url if isinstance(base_url, str) else ".")
                for pattern, targets in paths.items():
                    if isinstance(pattern, str) and isinstance(targets, list):
                        self._aliases.append(
                            (
                                pattern,
                                tuple(str(base / t) for t in targets if isinstance(t, str)),
                            )
                        )
        return self._aliases

    def _existing(self, candidates: Iterable[str]) -> list[str]:
        found: list[str] = []
        for candidate in candidates:
            try:
                path = normalize_source_path(candidate)
            except ValueError:
                continue
            if path in self._repository and path not in found:
                found.append(path)
        return found

    def _alias_candidates(self, specifier: str) -> list[str]:
        candidates: list[str] = []
        for pattern, targets in self._tsconfig_aliases():
            if pattern.endswith("*"):
                prefix = pattern[:-1]
                if not specifier.startswith(prefix):
                    continue
                rest = specifier[len(prefix) :]
                for target in targets:
                    candidates.extend(_source_variants(PurePosixPath(target.replace("*", rest))))
            elif pattern == specifier:
                for target in targets:
                    candidates.extend(_source_variants(PurePosixPath(target)))
        return candidates

    def _package_candidates(self, specifier: str) -> list[str]:
        split = split_package_specifier(specifier)
        if split is None:
            return []
        name, subpath = split
        package_dir = self._package_dir(name)
        if package_dir is None:
            return []
        root = PurePosixPath(package_dir)
        manifest = self._manifests.get(package_dir) or {}
        exports = manifest.get("exports")
        key = f"./{subpath}" if subpath else "."
        targets: list[str] = []
        if isinstance(exports, Mapping) and any(str(k).startswith(".") for k in exports):
            direct = _export_target(exports.get(key))
            if direct is not None:
                targets.append(direct)
            for pattern, value in exports.items():
                if isinstance(pattern, str) and "*" in pattern and subpath:
                    prefix, _, suffix = pattern.partition("*")
                    if key.startswith(prefix) and key.endswith(suffix):
                        middle = key[len(prefix) : len(key) - len(suffix)]
                        target = _export_target(value)
                        if target is not None:
                            targets.append(target.replace("*", middle))
        elif not subpath:
            direct = _export_target(exports)
            if direct is not None:
                targets.append(direct)
        if not subpath:
            targets.extend(
                value
                for field in _ENTRY_FIELDS
                if isinstance(value := manifest.get(field), str)
            )
            targets.extend(["src/index", "index"])
        else:
            targets.extend([subpath, f"src/{subpath}"])
        candidates: list[str] = []
        for target in targets:
            candidates.extend(_source_variants(root / target))
        return candidates

    def resolve(self, specifier: str) -> tuple[str, ...]:
        """Return repository files a bare specifier may load, most likely first."""

        if specifier in self._resolved:
            return self._resolved[specifier]
        found = self._existing(self._alias_candidates(specifier))
        if not found:
            found = self._existing(self._package_candidates(specifier))
        resolved = tuple(found[:1])
        self._resolved[specifier] = resolved
        return resolved
