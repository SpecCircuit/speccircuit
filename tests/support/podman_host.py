"""Shared gate for tests that need a real rootless Podman host and the pinned image.

Marker-gated tests skip when the host cannot run them, unless ``VERIFICATION_REQUIRE_PODMAN=1``
is set, in which case they fail explicitly so a mandatory CI job can never pass by skipping.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from speccircuit_adapters.execution import (
    PodmanExecutionEnvironment,
    is_unpinned_digest,
    load_image_lock,
)
from speccircuit_core.execution import ExecutionInfrastructureError

REPO_ROOT = Path(__file__).resolve().parents[2]
IMAGE_LOCK = REPO_ROOT / "containers" / "verification" / "image.lock.json"
REQUIRE_ENV = "VERIFICATION_REQUIRE_PODMAN"
DIGEST_ENV = "VERIFICATION_IMAGE_DIGEST"
REFERENCE_ENV = "VERIFICATION_IMAGE_REFERENCE"


def _unavailable(reason: str) -> None:
    if os.environ.get(REQUIRE_ENV) == "1":
        pytest.fail(f"rootless Podman is required by {REQUIRE_ENV}=1 but unavailable: {reason}")
    pytest.skip(f"rootless Podman unavailable: {reason}")


def pinned_image() -> tuple[str, str]:
    """Return ``(reference, digest)`` for the approved image or report unavailability."""

    digest = os.environ.get(DIGEST_ENV, "").strip()
    reference = os.environ.get(REFERENCE_ENV, "localhost/speccircuit-verification").strip()
    if not digest:
        lock = load_image_lock(IMAGE_LOCK)
        if not lock.pinned or is_unpinned_digest(lock.image_digest):
            _unavailable("image.lock.json is not pinned")
        digest = lock.image_digest
        reference = lock.image_reference
    return reference, digest


def real_environment(
    workspace_root: Path, *, dependency_root: Path | None = None
) -> PodmanExecutionEnvironment:
    """Build a real environment against the host or skip/fail per the gate rules."""

    podman = shutil.which("podman")
    if podman is None:
        _unavailable("podman executable not found")
    reference, digest = pinned_image()
    try:
        environment = PodmanExecutionEnvironment(
            podman_executable=podman,
            image_digest=digest,
            workspace_root=workspace_root,
            image_reference=reference,
            dependency_root=dependency_root,
        )
        preflight = environment.preflight()
    except ExecutionInfrastructureError as error:
        _unavailable(error.failure_code)
        raise AssertionError("unreachable") from error
    if not preflight.rootless or not preflight.image_present:
        _unavailable("preflight reported a non-rootless host or missing image")
    return environment


__all__ = ["DIGEST_ENV", "REFERENCE_ENV", "REQUIRE_ENV", "pinned_image", "real_environment"]
