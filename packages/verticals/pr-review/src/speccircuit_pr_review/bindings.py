"""Port bindings required by the PR-review vertical."""

from __future__ import annotations

from dataclasses import dataclass

from speccircuit_core.events import EventStore
from speccircuit_core.execution import RevisionArtifactProvider
from speccircuit_core.graph import GraphStore
from speccircuit_core.ports import KnowledgeStore, LlmProvider, PackageRegistry, VcsProvider
from speccircuit_core.runtime import SQLiteRequestCache

from .artifacts import PrReviewArtifactStore
from .behavior_analysis import BehaviorAnalyzer
from .coverage import CoverageSink
from .program_integration import ProgramIntegration
from .verification_stage import VerificationDependencies


@dataclass(frozen=True, slots=True)
class PrReviewDependencies:
    """Concrete capabilities used by one PR-review orchestrator.

    ``verification`` binds the protected verification kernel (store, artifact root,
    revision provider, executor, report normalizer). When it is absent the verification
    step is recorded as explicitly skipped; it never silently passes.

    ``coverage_sink`` receives each snapshot's full ``SnapshotCoverage`` (base and head)
    when the diff is fetched; without one, only the path-free summary reaches the step
    output.

    ``program`` binds the persistent semantic program (identity seeds, reconciliation,
    optional publication). Without it both program stages are explicitly skipped and the
    run output equals the v2 output plus those skipped stages.

    ``package_registry`` lets the reviewer read third-party library source at the
    version the repository lockfile pins; without it that tool is not offered.

    ``revision_archive`` materializes the head revision so the whole repository can be
    searched as text: unchanged importers of the change join the snapshot and the
    reviewer gets ``grep_repo``. Without it neither happens and the review is limited to
    the import neighborhood and on-demand ``get_file`` reads.
    """

    vcs: VcsProvider
    llm: LlmProvider
    knowledge: KnowledgeStore
    event_store: EventStore
    graph_store: GraphStore
    artifacts: PrReviewArtifactStore
    behavior_analyzer: BehaviorAnalyzer
    cache: SQLiteRequestCache | None = None
    verification: VerificationDependencies | None = None
    coverage_sink: CoverageSink | None = None
    program: ProgramIntegration | None = None
    package_registry: PackageRegistry | None = None
    revision_archive: RevisionArtifactProvider | None = None
