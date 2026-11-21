"""Port adapters and explicitly deferred stubs."""

from .docs import DeferredDocsProvider, DocsProvider, StubDocsProvider
from .evidence import (
    ReportBounds,
    normalize_command_reports,
    normalize_report,
    parse_generic_json,
    parse_junit,
)
from .execution import (
    EnvironmentRunExecutor,
    PodmanExecutionEnvironment,
    PodmanPreflight,
    VerificationImageLock,
    is_unpinned_digest,
    load_image_lock,
)
from .issues import DeferredIssueTracker, IssueTracker, StubIssueTracker
from .knowledge import MarkdownKnowledgeStore
from .llm import (
    FallbackLlmProvider,
    FoundryProvider,
    ModelFallbackWindow,
    azure_cli_token_provider,
)
from .notify import NoOpNotificationSink, NotificationSink, StubNotificationSink
from .orchestrator import N8nOrchestrator
from .packages import NpmRegistry, NpmRegistryError
from .vcs import (
    ArchiveBounds,
    ArchivePolicyError,
    BitbucketError,
    BitbucketProvider,
    BitbucketRevisionArtifactProvider,
    GitHubError,
    GitHubProvider,
    GitHubRevisionArtifactProvider,
    LocalGitError,
    LocalGitRepository,
    LocalGitRevisionArtifactProvider,
    RevisionArtifactError,
    RevisionArtifactUnsupported,
    is_secret_prone_path,
    validate_tar_members,
)
from .verification import (
    ArtifactBoundError,
    ArtifactRootError,
    LocalArtifactRoot,
    SQLiteVerificationStore,
)

__version__ = "0.0.1"

__all__ = [
    "ArchiveBounds",
    "ArchivePolicyError",
    "ArtifactBoundError",
    "ArtifactRootError",
    "BitbucketError",
    "BitbucketProvider",
    "BitbucketRevisionArtifactProvider",
    "DeferredDocsProvider",
    "DeferredIssueTracker",
    "DocsProvider",
    "EnvironmentRunExecutor",
    "FallbackLlmProvider",
    "FoundryProvider",
    "ModelFallbackWindow",
    "GitHubError",
    "GitHubProvider",
    "GitHubRevisionArtifactProvider",
    "IssueTracker",
    "LocalArtifactRoot",
    "LocalGitError",
    "LocalGitRepository",
    "LocalGitRevisionArtifactProvider",
    "MarkdownKnowledgeStore",
    "N8nOrchestrator",
    "NpmRegistry",
    "NpmRegistryError",
    "NoOpNotificationSink",
    "NotificationSink",
    "PodmanExecutionEnvironment",
    "PodmanPreflight",
    "ReportBounds",
    "RevisionArtifactError",
    "RevisionArtifactUnsupported",
    "SQLiteVerificationStore",
    "VerificationImageLock",
    "StubDocsProvider",
    "StubIssueTracker",
    "StubNotificationSink",
    "azure_cli_token_provider",
    "is_secret_prone_path",
    "is_unpinned_digest",
    "load_image_lock",
    "normalize_command_reports",
    "normalize_report",
    "parse_generic_json",
    "parse_junit",
    "validate_tar_members",
]
