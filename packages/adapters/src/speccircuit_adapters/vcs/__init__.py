"""Version-control adapters."""

from .archive_policy import (
    ARCHIVE_FORMAT,
    ARCHIVE_MEDIA_TYPE,
    ArchiveBounds,
    ArchiveEntry,
    ArchivePolicyError,
    build_deterministic_tar,
    expansion_ratio_exceeded,
    validate_tar_members,
)
from .bitbucket import BitbucketError, BitbucketProvider, BitbucketRevisionArtifactProvider
from .github import GitHubError, GitHubProvider, GitHubRevisionArtifactProvider
from .local_git import LocalGitError, LocalGitRepository, is_secret_prone_path
from .revision_artifact import (
    LocalGitRevisionArtifactProvider,
    RevisionArtifactError,
    RevisionArtifactUnsupported,
)

__all__ = [
    "ARCHIVE_FORMAT",
    "ARCHIVE_MEDIA_TYPE",
    "ArchiveBounds",
    "ArchiveEntry",
    "ArchivePolicyError",
    "BitbucketError",
    "BitbucketProvider",
    "BitbucketRevisionArtifactProvider",
    "GitHubError",
    "GitHubProvider",
    "GitHubRevisionArtifactProvider",
    "LocalGitError",
    "LocalGitRepository",
    "LocalGitRevisionArtifactProvider",
    "RevisionArtifactError",
    "RevisionArtifactUnsupported",
    "build_deterministic_tar",
    "expansion_ratio_exceeded",
    "is_secret_prone_path",
    "validate_tar_members",
]
