"""Protected profile and policy loading.

Profiles and policies are installed package resources or JSON documents under an
operator-approved absolute root. They are never read from the repository under
verification, a workspace, or a relative path, and a document that fails strict
validation is rejected rather than partially applied.
"""

from __future__ import annotations

import json
import os
import stat
from importlib.resources import files
from pathlib import Path

from pydantic import ValidationError

from .models import VerificationPolicy, VerificationProfile

MAX_RESOURCE_BYTES = 512 * 1024
_PROFILE_SUFFIX = ".profile.json"
_POLICY_SUFFIX = ".policy.json"


class ProtectedResourceError(ValueError):
    """A profile or policy could not be loaded from a protected location."""


def _parse(raw: bytes, label: str) -> object:
    if len(raw) > MAX_RESOURCE_BYTES:
        raise ProtectedResourceError(f"{label} exceeds the resource size bound")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ProtectedResourceError(f"{label} is not valid UTF-8 JSON") from error


def _installed(package: str, name: str) -> bytes:
    resource = files(package).joinpath(name)
    if not resource.is_file():
        raise ProtectedResourceError(f"installed resource is missing: {package}/{name}")
    return resource.read_bytes()


def load_installed_profile(profile_id: str, version: int) -> VerificationProfile:
    """Load an installed profile by exact identity and version."""

    name = f"{profile_id.replace('.', '-')}.v{int(version)}.json"
    try:
        profile = VerificationProfile.model_validate(
            _parse(_installed("speccircuit_verification.profiles", name), name)
        )
    except ValidationError as error:
        raise ProtectedResourceError(f"installed profile {name} is invalid") from error
    if (profile.profile_id, profile.version) != (profile_id, version):
        raise ProtectedResourceError("installed profile identity does not match its file")
    return profile


def load_installed_policy(policy_id: str, version: int) -> VerificationPolicy:
    """Load an installed policy by exact identity and version."""

    name = f"{policy_id.replace('.', '-')}.v{int(version)}.json"
    try:
        policy = VerificationPolicy.model_validate(
            _parse(_installed("speccircuit_verification.policies", name), name)
        )
    except ValidationError as error:
        raise ProtectedResourceError(f"installed policy {name} is invalid") from error
    if (policy.policy_id, policy.version) != (policy_id, version):
        raise ProtectedResourceError("installed policy identity does not match its file")
    return policy


def _approved_root(root: Path | str) -> Path:
    candidate = Path(root)
    if not candidate.is_absolute():
        raise ProtectedResourceError("protected resource root must be absolute")
    if candidate.is_symlink():
        raise ProtectedResourceError("protected resource root must not be a symlink")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ProtectedResourceError("protected resource root is unavailable") from error
    if not resolved.is_dir():
        raise ProtectedResourceError("protected resource root must be a directory")
    mode = resolved.stat().st_mode
    if mode & stat.S_IWOTH:
        raise ProtectedResourceError("protected resource root must not be world-writable")
    return resolved


def _protected_file(root: Path, path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ProtectedResourceError(f"protected resource must be a regular file: {path.name}")
    if not path.resolve(strict=True).is_relative_to(root):
        raise ProtectedResourceError("protected resource escapes its root")
    if path.stat().st_mode & stat.S_IWOTH:
        raise ProtectedResourceError(f"protected resource must not be world-writable: {path.name}")
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)) as handle:
        return handle.read(MAX_RESOURCE_BYTES + 1)


def load_profiles_from_root(root: Path | str) -> tuple[VerificationProfile, ...]:
    """Load every ``*.profile.json`` under an operator-approved absolute root."""

    approved = _approved_root(root)
    profiles: list[VerificationProfile] = []
    for path in sorted(approved.iterdir()):
        if not path.name.endswith(_PROFILE_SUFFIX):
            continue
        try:
            document = _parse(_protected_file(approved, path), path.name)
            profiles.append(VerificationProfile.model_validate(document))
        except ValidationError as error:
            raise ProtectedResourceError(f"profile {path.name} is invalid") from error
    keys = [(profile.profile_id, profile.version) for profile in profiles]
    if len(keys) != len(set(keys)):
        raise ProtectedResourceError("duplicate profile identity under the protected root")
    return tuple(profiles)


def load_policies_from_root(root: Path | str) -> tuple[VerificationPolicy, ...]:
    """Load every ``*.policy.json`` under an operator-approved absolute root."""

    approved = _approved_root(root)
    policies: list[VerificationPolicy] = []
    for path in sorted(approved.iterdir()):
        if not path.name.endswith(_POLICY_SUFFIX):
            continue
        try:
            document = _parse(_protected_file(approved, path), path.name)
            policies.append(VerificationPolicy.model_validate(document))
        except ValidationError as error:
            raise ProtectedResourceError(f"policy {path.name} is invalid") from error
    keys = [(policy.policy_id, policy.version) for policy in policies]
    if len(keys) != len(set(keys)):
        raise ProtectedResourceError("duplicate policy identity under the protected root")
    return tuple(policies)


class ProtectedRegistry:
    """Resolve profiles and policies by exact identity from installed or approved sources."""

    def __init__(
        self,
        *,
        profiles: tuple[VerificationProfile, ...] = (),
        policies: tuple[VerificationPolicy, ...] = (),
    ) -> None:
        self._profiles = {(p.profile_id, p.version): p for p in profiles}
        self._policies = {(p.policy_id, p.version): p for p in policies}

    @classmethod
    def installed(cls) -> ProtectedRegistry:
        return cls(
            profiles=(
                load_installed_profile("pilot.python", 1),
                load_installed_profile("pilot.typescript", 1),
                load_installed_profile("pilot.typescript", 2),
                load_installed_profile("pilot.typescript", 3),
            ),
            policies=(
                load_installed_policy("pilot.python", 1),
                load_installed_policy("pilot.typescript", 1),
            ),
        )

    @classmethod
    def from_root(cls, root: Path | str) -> ProtectedRegistry:
        return cls(
            profiles=load_profiles_from_root(root),
            policies=load_policies_from_root(root),
        )

    def profile(self, profile_id: str, version: int) -> VerificationProfile:
        try:
            return self._profiles[(profile_id, version)]
        except KeyError:
            raise ProtectedResourceError(f"unknown profile {profile_id} v{version}") from None

    def policy(self, policy_id: str, version: int) -> VerificationPolicy:
        try:
            return self._policies[(policy_id, version)]
        except KeyError:
            raise ProtectedResourceError(f"unknown policy {policy_id} v{version}") from None

    @property
    def profiles(self) -> tuple[VerificationProfile, ...]:
        return tuple(self._profiles.values())

    @property
    def policies(self) -> tuple[VerificationPolicy, ...]:
        return tuple(self._policies.values())


__all__ = [
    "MAX_RESOURCE_BYTES",
    "ProtectedRegistry",
    "ProtectedResourceError",
    "load_installed_policy",
    "load_installed_profile",
    "load_policies_from_root",
    "load_profiles_from_root",
]
