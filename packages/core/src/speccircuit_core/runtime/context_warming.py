"""Deterministic pull-request context warming."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from speccircuit_core.graph import DependencyGraph
from speccircuit_core.models import KnowledgeNote, KnowledgeRef, OperationContext, PRMetadata
from speccircuit_core.ports import KnowledgeStore


def _counts(graph: DependencyGraph | Mapping[str, int]) -> dict[str, int]:
    if isinstance(graph, DependencyGraph):
        result = {
            "edges": len(graph.edges),
            "errors": len(graph.errors),
            "files": sum(node.kind == "file" for node in graph.nodes.values()),
            "nodes": len(graph.nodes),
            "symbols": sum(node.kind != "file" for node in graph.nodes.values()),
        }
    else:
        result = {str(key): int(value) for key, value in graph.items()}
    return dict(sorted(result.items()))


def build_context_markdown(
    pull_request: PRMetadata,
    graph: DependencyGraph | Mapping[str, int],
    conventions: Sequence[str] = (),
) -> str:
    """Build stable what/why/approach markdown from normalized inputs."""
    counts = ", ".join(f"{key}={value}" for key, value in _counts(graph).items())
    why = pull_request.description.strip() or "No pull-request description was provided."
    items = [item.strip() for item in sorted(set(conventions)) if item.strip()]
    convention_lines: list[str] = []
    for item in items:
        if "\n" in item:
            convention_lines.extend(["", item, ""])
        else:
            convention_lines.append(f"- {item}")
    if items:
        convention_lines.append(
            "- A changed line that breaks one of these conventions is a `conventions` "
            "finding: name the rule's source path and quote the sentence it breaks. "
            "Existing violations on unchanged lines are not findings."
        )
    else:
        convention_lines = ["- No repository-specific conventions were provided."]
    lines = [
        "# Review Context",
        "",
        "## What",
        f"- Repository: {pull_request.repository}",
        f"- Pull request: {pull_request.pull_request_id} — {pull_request.title}",
        f"- Change: `{pull_request.source_branch}` → `{pull_request.target_branch}`",
        f"- Graph: {counts}",
        "",
        "## Why",
        why,
        "",
        "## Approach",
        "- Review the stored diff and graph/source snapshots; do not read the working tree.",
        "- Prioritize correctness, security, architecture, performance, and missing tests.",
        "- Apply these repository conventions:",
        *convention_lines,
        "",
    ]
    return "\n".join(lines)


def warm_context(
    pull_request: PRMetadata,
    graph: DependencyGraph | Mapping[str, int],
    conventions: Sequence[str],
    knowledge_store: KnowledgeStore,
    context: OperationContext,
) -> tuple[KnowledgeRef, str]:
    """Write warmed context through the adapter and return its reference and body."""
    text = build_context_markdown(pull_request, graph, conventions)
    key = f"review-context/{pull_request.repository}/{pull_request.pull_request_id}"
    note = KnowledgeNote(
        key=key,
        title=f"Review context: {pull_request.title}",
        body=text,
        tags=("review-context",),
        metadata={
            "pull_request_id": pull_request.pull_request_id,
            "repository": pull_request.repository,
            "run_id": context.run_id,
        },
    )
    return knowledge_store.write(note, context), text


warm_review_context = warm_context
