"""Third-party library source at the exact version the reviewed repository locks."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from pathlib import PurePosixPath

from pydantic import JsonValue

from speccircuit_core.models import OperationContext
from speccircuit_core.ports import PackageRegistry

LOCKFILES = ("pnpm-lock.yaml", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock")
MAX_LIBRARY_FILE_CHARS = 150_000
_PACKAGE_NAME = re.compile(r"^(?:@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*$", re.I)
_VERSION = re.compile(r"^\d+\.\d+\.\d+[\w.+-]*$")


def _version_key(version: str) -> tuple[tuple[int, ...], int, str]:
    core, _, pre = version.partition("-")
    numbers = tuple(int(part) for part in re.findall(r"\d+", core.split("+")[0])[:3])
    # A release outranks its own prereleases.
    return numbers, 0 if pre else 1, pre


def _pnpm_versions(text: str, name: str) -> set[str]:
    escaped = re.escape(name)
    pattern = re.compile(
        rf"^\s+['\"]?/?{escaped}[@/](\d+\.\d+\.\d+[^:('\"\s]*)",
        re.M,
    )
    return set(pattern.findall(text))


def _npm_versions(text: str, name: str) -> set[str]:
    try:
        payload = json.loads(text)
    except ValueError:
        return set()
    versions: set[str] = set()
    packages = payload.get("packages") if isinstance(payload, Mapping) else None
    if isinstance(packages, Mapping):
        suffix = f"node_modules/{name}"
        for key, value in packages.items():
            if isinstance(key, str) and key.endswith(suffix) and isinstance(value, Mapping):
                version = value.get("version")
                if isinstance(version, str):
                    versions.add(version)

    def walk(dependencies: object) -> None:
        if not isinstance(dependencies, Mapping):
            return
        for key, value in dependencies.items():
            if not isinstance(value, Mapping):
                continue
            version = value.get("version")
            if key == name and isinstance(version, str):
                versions.add(version)
            walk(value.get("dependencies"))

    walk(payload.get("dependencies") if isinstance(payload, Mapping) else None)
    return versions


def _yarn_versions(text: str, name: str) -> set[str]:
    versions: set[str] = set()
    escaped = re.escape(name)
    header = re.compile(rf'^"?{escaped}@[^\n]*:\s*$', re.M)
    for match in header.finditer(text):
        block = text[match.end() : match.end() + 400]
        found = re.search(r'^\s+version:?\s+"?([^"\s]+)"?', block, re.M)
        if found:
            versions.add(found.group(1))
    return versions


def locked_versions(lockfiles: Mapping[str, str], name: str) -> list[str]:
    """Every version of ``name`` the lockfiles pin, highest first."""

    versions: set[str] = set()
    for path, text in lockfiles.items():
        file_name = PurePosixPath(path).name
        if file_name == "pnpm-lock.yaml":
            versions |= _pnpm_versions(text, name)
        elif file_name in {"package-lock.json", "npm-shrinkwrap.json"}:
            versions |= _npm_versions(text, name)
        elif file_name == "yarn.lock":
            versions |= _yarn_versions(text, name)
    return sorted(
        (version for version in versions if _VERSION.match(version)),
        key=_version_key,
        reverse=True,
    )


def _split_requested(package: str) -> tuple[str, str | None]:
    at = package.rfind("@")
    if at > 0:
        return package[:at], package[at + 1 :] or None
    return package, None


class LockfileLibrarySource:
    """Serve ``get_library_file``: lockfile-pinned version, registry-fetched files.

    ``read_repository_file`` reads a head-revision path (None when absent); lockfiles
    are read once, on the first library request, so a review that never asks costs
    nothing.
    """

    def __init__(
        self,
        registry: PackageRegistry,
        read_repository_file: Callable[[str], str | None],
        context: OperationContext,
    ) -> None:
        self._registry = registry
        self._read_repository_file = read_repository_file
        self._context = context
        self._lockfiles: dict[str, str] | None = None

    def _locks(self) -> dict[str, str]:
        if self._lockfiles is None:
            self._lockfiles = {}
            for path in LOCKFILES:
                try:
                    text = self._read_repository_file(path)
                except Exception:  # an unreadable lockfile is an absent lockfile
                    text = None
                if text:
                    self._lockfiles[path] = text
        return self._lockfiles

    def read(self, package: str, path: str | None) -> Mapping[str, JsonValue]:
        name, requested = _split_requested(package)
        if not _PACKAGE_NAME.match(name):
            raise LookupError(f"{name!r} is not an npm package name")
        versions = locked_versions(self._locks(), name)
        if requested is not None:
            if requested not in versions:
                raise LookupError(
                    f"{name}@{requested} is not pinned by the repository lockfile; "
                    f"locked versions: {', '.join(versions) or 'none'}"
                )
            version = requested
        elif versions:
            version = versions[0]
        else:
            raise LookupError(f"{name} is not pinned by any repository lockfile")
        files = self._registry.package_files(name, version, self._context)
        result: dict[str, JsonValue] = {"package": name, "version": version}
        if len(versions) > 1:
            result["other_locked_versions"] = [item for item in versions if item != version]
        if path is None:
            result["files"] = sorted(files)
            return result
        cleaned = path.strip().removeprefix("./").lstrip("/")
        if cleaned.startswith(f"node_modules/{name}/"):
            cleaned = cleaned.removeprefix(f"node_modules/{name}/")
        if ".." in cleaned.split("/"):
            raise LookupError("library paths may not traverse upward")
        content = files.get(cleaned)
        if content is None:
            raise LookupError(f"{cleaned} is not a text file in {name}@{version}")
        if len(content) > MAX_LIBRARY_FILE_CHARS:
            result["truncated"] = True
            content = content[:MAX_LIBRARY_FILE_CHARS]
        result["path"] = cleaned
        result["content"] = content
        return result


__all__ = ["LOCKFILES", "LockfileLibrarySource", "locked_versions"]
