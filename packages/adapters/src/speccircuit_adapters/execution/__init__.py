"""Execution adapters: the environment lifecycle driver and rootless Podman isolation."""

from .executor import (
    DEADLINE_FAILURE_CODE,
    DESTROY_FAILURE_CODE,
    UNEXPECTED_FAILURE_CODE,
    EnvironmentRunExecutor,
)
from .extract_archive import EXIT_REJECTED
from .extract_archive import SOURCE as EXTRACT_ARCHIVE_SOURCE
from .image import (
    UNPINNED_IMAGE_DIGEST,
    ScanSummary,
    ToolchainEntry,
    VerificationImageLock,
    is_unpinned_digest,
    load_image_lock,
)
from .podman import (
    CONTAINER_USER,
    CONTAINER_WORKSPACE,
    DEPENDENCY_LOCKFILES,
    PodmanExecutionEnvironment,
    PodmanPreflight,
    RunOutcome,
    revision_lockfile_digest,
    subprocess_runner,
)

__all__ = [
    "CONTAINER_USER",
    "CONTAINER_WORKSPACE",
    "DEADLINE_FAILURE_CODE",
    "DEPENDENCY_LOCKFILES",
    "DESTROY_FAILURE_CODE",
    "EXIT_REJECTED",
    "EXTRACT_ARCHIVE_SOURCE",
    "UNEXPECTED_FAILURE_CODE",
    "UNPINNED_IMAGE_DIGEST",
    "EnvironmentRunExecutor",
    "PodmanExecutionEnvironment",
    "PodmanPreflight",
    "RunOutcome",
    "ScanSummary",
    "ToolchainEntry",
    "VerificationImageLock",
    "is_unpinned_digest",
    "load_image_lock",
    "revision_lockfile_digest",
    "subprocess_runner",
]
