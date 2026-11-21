"""Whole-revision text index for review context the import graph cannot reach."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from speccircuit_core.execution import ArtifactRef, RevisionArtifactProvider, SourceRevision
from speccircuit_core.execution.models import ArtifactClassification
from speccircuit_core.runtime import InMemoryRepositorySearch

# Provider tarballs that wrap every member in one generated top-level directory; the
# adapters' archive policy owns the name, and this package may not import adapters.
_PREFIXED_ARCHIVE_MEDIA_TYPE = "application/vnd.speccircuit.prefixed-tar+gzip"


@dataclass(slots=True)
class _CapturingSink:
    """An ``ArtifactSink`` that keeps the archive in memory for one index build."""

    content: bytes = b""
    media_type: str = ""

    def store(
        self,
        content: bytes,
        *,
        media_type: str,
        classification: ArtifactClassification,
    ) -> ArtifactRef:
        self.content = content
        self.media_type = media_type
        digest = hashlib.sha256(content).hexdigest()
        return ArtifactRef(
            digest=digest,
            size_bytes=len(content),
            media_type=media_type,
            classification=classification,
            storage_id=f"memory-{digest[:16]}",
        )


def build_repository_search(
    provider: RevisionArtifactProvider,
    *,
    repository: str,
    base_sha: str,
    head_sha: str,
) -> InMemoryRepositorySearch:
    """Materialize ``head_sha`` through the provider and index its text files."""

    sink = _CapturingSink()
    provider.materialize_revision(
        SourceRevision(repository=repository, base_sha=base_sha, head_sha=head_sha), sink
    )
    if not sink.content:
        raise RuntimeError("revision provider stored no archive")
    return InMemoryRepositorySearch.from_tar(
        sink.content,
        revision=head_sha,
        strip_top_level=sink.media_type == _PREFIXED_ARCHIVE_MEDIA_TYPE,
    )
