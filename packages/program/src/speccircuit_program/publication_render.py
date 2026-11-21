"""Allowlisted, deterministic rendering of publication payloads.

Payloads are built only from typed records: semantic-change summaries the product derived
from canonical models, counts, status codes, identifiers, and digests. They never contain
source, diff hunks, prompts, model prose (item summaries, assumptions, notes), raw evidence,
secrets, or filesystem paths: source references are not rendered at all. Every free-text
value that does appear (behavior and step titles inside change summaries) is escaped for
Markdown, stripped of HTML and mentions, collapsed to one line, and truncated. Output is
bounded per provider and truncated with an explicit marker, so a preview and the published
payload share one digest.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from speccircuit_core.program import (
    PROTECTED_SCOPE_STATEMENT,
    Conclusion,
    PublicationPayload,
    SemanticComparison,
    SnapshotCoverage,
)

from .ports import ProtectedGateSummary

TEMPLATE_VERSION = "publication_template_v1"
INFORMATIONAL_STATEMENT = (
    "Informational only: a product-computed behavior comparison. It is not behavior "
    "acceptance, a conformance proof, semantic truth, or merge safety."
)
HUMAN_DECISION_STATEMENT = "Human review decision: not recorded by this product."
# The verification gate's rationale code for a publication scope with nothing required.
# Kept as a string so this package stays independent of the verification models;
# ``tests/test_program_publication.py`` ties it to the verification vocabulary.
NO_REQUIREMENTS_IN_SCOPE = "gate_no_requirements_in_scope"
NOTHING_REQUIRED_STATEMENT = (
    "Nothing was required: the active policy names no protected requirement for "
    "publication, so this status neither passes nor fails."
)
EVIDENCE_MISSING_STATEMENT = (
    "Required evidence is missing or inconclusive, so the protected requirements are not satisfied."
)
_TRUNCATION_MARKER = "\n\n_[truncated to fit the provider limit]_"


@dataclass(frozen=True, slots=True)
class ProviderLimits:
    title: int
    summary: int
    body: int


PROVIDER_LIMITS: Mapping[str, ProviderLimits] = {
    # Check run output summary/text 65,535; issue comment 65,536.
    "github": ProviderLimits(title=200, summary=60_000, body=60_000),
    # Code Insights report details 2,000; PR comment text is kept well under 32,768.
    "bitbucket_dc": ProviderLimits(title=200, summary=1_900, body=30_000),
}
_DEFAULT_LIMITS = ProviderLimits(title=200, summary=1_900, body=30_000)

_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|~>])")
_HTML_TAG = re.compile(r"<[^>]*>")
_WHITESPACE = re.compile(r"\s+")


def escape_text(value: str, limit: int = 160) -> str:
    """Make arbitrary text inert in GitHub and Bitbucket Markdown and bound its length."""

    text = unicodedata.normalize("NFKC", value)
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C" or ch == " ")
    text = _HTML_TAG.sub("", text).replace("<", "").replace(">", "")
    text = _WHITESPACE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    text = _MARKDOWN_SPECIAL.sub(r"\\\1", text)
    # A word joiner after "@" stops provider mentions without changing the visible text.
    return text.replace("@", "@⁠")


def _bounded(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    keep = max(0, limit - len(_TRUNCATION_MARKER))
    return text[:keep].rstrip() + _TRUNCATION_MARKER, True


@dataclass(frozen=True, slots=True)
class BehaviorSection:
    behavior_id: str
    title: str
    vs_current: SemanticComparison | None
    vs_desired: SemanticComparison | None = None


@dataclass(frozen=True, slots=True)
class PublicationContent:
    comparison_set_id: str
    behavior_revision_digest: str
    head_revision: str
    sections: Sequence[BehaviorSection]
    unreconciled: Mapping[str, int] = field(default_factory=dict)
    ambiguity_count: int = 0
    coverage: SnapshotCoverage | None = None
    coverage_digest: str | None = None
    gate: ProtectedGateSummary | None = None
    supersedes: str | None = None


def _change_lines(comparison: SemanticComparison, limit: int = 50) -> list[str]:
    lines = []
    for change in comparison.diff.changes[:limit]:
        step = getattr(change, "step_id", None)
        label = change.type.replace("_", " ")
        target = f" `{escape_text(step, 64)}`" if step else ""
        lines.append(f"- {label}{target}: {escape_text(change.summary, 200)}")
    omitted = len(comparison.diff.changes) - limit
    if omitted > 0:
        lines.append(f"- … {omitted} more changes not listed")
    return lines


def _coverage_lines(content: PublicationContent) -> list[str]:
    coverage = content.coverage
    if coverage is None:
        return ["Coverage: not recorded for this review (treat as partial)."]
    reasons: dict[str, int] = {}
    for item in coverage.omitted_paths:
        reasons[item.reason] = reasons.get(item.reason, 0) + 1
    state = "partial" if coverage.partial else "complete"
    lines = [
        f"Coverage: **{state}** — {len(coverage.collected_paths)} of "
        f"{coverage.requested_paths} requested paths collected."
    ]
    if reasons:
        lines.append(
            "Omitted by reason: "
            + ", ".join(f"{reason} {count}" for reason, count in sorted(reasons.items()))
            + "."
        )
    flags = [
        name
        for name, value in (
            ("file limit reached", coverage.file_limit_reached),
            ("provider tree truncated", coverage.provider_tree_truncated),
            ("provider compare truncated", coverage.provider_compare_truncated),
        )
        if value
    ]
    if flags:
        lines.append("Truncation: " + ", ".join(flags) + ".")
    if coverage.unresolved_imports:
        lines.append(f"Unresolved imports: {coverage.unresolved_imports}.")
    if coverage.unsupported_languages:
        lines.append(
            "Unsupported languages: "
            + ", ".join(escape_text(lang, 32) for lang in coverage.unsupported_languages)
            + "."
        )
    return lines


def _layer_lines(gate: ProtectedGateSummary | None) -> list[str]:
    if gate is None:
        return [
            "Check status: no verification recorded.",
            "Claim support: no assessments recorded.",
            "Protected gate: no decision recorded.",
            HUMAN_DECISION_STATEMENT,
        ]

    def counts(values: Mapping[str, int]) -> str:
        if not values:
            return "none recorded"
        return ", ".join(f"{escape_text(k, 32)} {int(v)}" for k, v in sorted(values.items()))

    gate_status = "no decision recorded" if gate.gate_status is None else gate.gate_status
    return [
        f"Check status (executable evidence): {counts(gate.check_status_counts)}.",
        f"Claim support (assessment): {counts(gate.claim_support_counts)}.",
        f"Protected gate ({gate.mode} mode, scoped to named protected requirements): "
        f"{escape_text(gate_status, 40)}.",
        HUMAN_DECISION_STATEMENT,
    ]


def _identity_lines(content: PublicationContent) -> list[str]:
    lines = [
        f"Comparison set: `{content.comparison_set_id}`",
        f"Behavior revisions digest: `{content.behavior_revision_digest}`",
        f"Head revision: `{content.head_revision}`",
        f"Template: `{TEMPLATE_VERSION}`",
    ]
    if content.coverage_digest:
        lines.append(f"Coverage digest: `{content.coverage_digest}`")
    if content.supersedes:
        lines.append(f"Supersedes: `{content.supersedes}`")
    return lines


def _report_body(content: PublicationContent) -> str:
    parts = [f"**{INFORMATIONAL_STATEMENT}**", ""]
    if not content.sections:
        parts.append("No reconciled project behaviors are in scope for this review.")
    for section in content.sections:
        parts.append(
            f"### {escape_text(section.title, 120)} (`{escape_text(section.behavior_id, 64)}`)"
        )
        for label, comparison in (
            ("Against accepted current", section.vs_current),
            ("Against approved desired", section.vs_desired),
        ):
            if comparison is None:
                continue
            status = comparison.diff.status.replace("_", " ")
            parts.append(f"{label}: **{status}** ({len(comparison.diff.changes)} changes)")
            parts.extend(_change_lines(comparison))
            if comparison.ambiguity_candidate_ids:
                parts.append(
                    f"Unresolved ambiguity: {len(comparison.ambiguity_candidate_ids)} candidates."
                )
        parts.append("")
    if content.unreconciled:
        parts.append(
            "Not in project history or awaiting a human reconciliation decision: "
            + ", ".join(f"{kind} {count}" for kind, count in sorted(content.unreconciled.items()))
            + "."
        )
    if content.ambiguity_count:
        parts.append(
            f"**Unresolved ambiguity: {content.ambiguity_count} candidates.** Nothing ambiguous "
            "is shown as conformance."
        )
    parts.extend(["", *_coverage_lines(content), "", *_layer_lines(content.gate), ""])
    parts.extend(_identity_lines(content))
    return "\n".join(parts)


def _summary(content: PublicationContent) -> str:
    changed = sum(
        1
        for section in content.sections
        if section.vs_current is not None and section.vs_current.diff.status != "no_changes"
    )
    coverage = (
        "coverage not recorded"
        if content.coverage is None
        else ("partial coverage" if content.coverage.partial else "complete coverage")
    )
    ambiguity = (
        f"{content.ambiguity_count} unresolved ambiguity"
        if content.ambiguity_count
        else "no unresolved ambiguity"
    )
    return (
        f"{changed} of {len(content.sections)} project behaviors differ from accepted current; "
        f"{ambiguity}; {coverage}. {INFORMATIONAL_STATEMENT}"
    )


def _nothing_required(gate: ProtectedGateSummary) -> bool:
    return gate.gate_status == "inconclusive" and NO_REQUIREMENTS_IN_SCOPE in gate.rationale_codes


def protected_conclusion(gate: ProtectedGateSummary) -> Conclusion:
    """Frozen mapping.

    Only satisfied requirements pass. An ``inconclusive`` gate is neutral only when the
    policy required nothing; every other status, including ``inconclusive`` because
    required evidence is missing and any status this mapping does not know, fails.
    """

    if gate.gate_status == "requirements_satisfied":
        return "success"
    if _nothing_required(gate):
        return "neutral"
    return "failure"


def _inconclusive_reason(gate: ProtectedGateSummary) -> str | None:
    if gate.gate_status != "inconclusive":
        return None
    return NOTHING_REQUIRED_STATEMENT if _nothing_required(gate) else EVIDENCE_MISSING_STATEMENT


def render_payloads(
    content: PublicationContent, provider_kind: str, *, include_protected: bool
) -> tuple[PublicationPayload, ...]:
    limits = PROVIDER_LIMITS.get(provider_kind, _DEFAULT_LIMITS)
    summary, summary_truncated = _bounded(_summary(content), limits.summary)
    body, body_truncated = _bounded(_report_body(content), limits.body)
    title = f"Behavior comparison (informational): {len(content.sections)} behaviors"
    payloads = [
        PublicationPayload(
            artifact_kind="comparison_report",
            title=title[: limits.title],
            summary=summary,
            body=body,
            conclusion="neutral",
            truncated=summary_truncated or body_truncated,
        ),
        PublicationPayload(
            artifact_kind="comparison_comment",
            title=title[: limits.title],
            summary=summary,
            body=body,
            conclusion="neutral",
            truncated=summary_truncated or body_truncated,
        ),
    ]
    if include_protected and content.gate is not None:
        gate = content.gate
        conclusion = protected_conclusion(gate)
        status = gate.gate_status or "no decision"
        reason = _inconclusive_reason(gate)
        protected_body = "\n".join(
            [
                f"**Protected machine requirements: {escape_text(status, 40)}.**",
                *([] if reason is None else [reason]),
                f"Scope: {PROTECTED_SCOPE_STATEMENT}.",
                "",
                *_layer_lines(gate),
                "",
                f"Decision: `{escape_text(gate.decision_id or 'none', 64)}`",
                f"Decision digest: `{gate.decision_digest or 'none'}`",
                f"Head revision: `{content.head_revision}`",
                f"Template: `{TEMPLATE_VERSION}`",
            ]
        )
        body_text, truncated = _bounded(protected_body, limits.body)
        payloads.append(
            PublicationPayload(
                artifact_kind="protected_requirements",
                title=f"Requirements {escape_text(status, 40)} ({PROTECTED_SCOPE_STATEMENT})",
                summary=_bounded(
                    f"Protected requirements: {escape_text(status, 40)}. "
                    + ("" if reason is None else f"{reason} ")
                    + f"Scope: {PROTECTED_SCOPE_STATEMENT}.",
                    limits.summary,
                )[0],
                body=body_text,
                conclusion=conclusion,
                truncated=truncated,
            )
        )
    return tuple(payloads)


__all__ = [
    "EVIDENCE_MISSING_STATEMENT",
    "HUMAN_DECISION_STATEMENT",
    "INFORMATIONAL_STATEMENT",
    "NOTHING_REQUIRED_STATEMENT",
    "NO_REQUIREMENTS_IN_SCOPE",
    "PROVIDER_LIMITS",
    "TEMPLATE_VERSION",
    "BehaviorSection",
    "PublicationContent",
    "escape_text",
    "protected_conclusion",
    "render_payloads",
]
