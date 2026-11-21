"""Focused tests for the generic behavior comparison artifact contract."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from speccircuit_core.behavior import (
    ABSENT_BEHAVIOR_TEXT,
    ActionStep,
    BehaviorComparison,
    BehaviorComparisonItem,
    BehaviorComparisonSummary,
    BehaviorModel,
    SourceRef,
    canonical_comparison_json,
    compute_comparison_content_sha,
    create_behavior_comparison_item,
    diff_behavior,
    render_drakon,
    render_drakon_diff,
)

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
OTHER_SHA = "c" * 40


def _model(
    step_title: str,
    *,
    evidence_revision: str,
    behavior_id: str = "behavior_checkout",
) -> BehaviorModel:
    return BehaviorModel(
        id=behavior_id,
        title="Checkout",
        body=(
            ActionStep(
                id="step_charge",
                title=step_title,
                source_refs=(
                    SourceRef(
                        repo_relative_path="src/checkout.ts",
                        revision=evidence_revision,
                        role="implementation",
                    ),
                ),
            ),
        ),
    )


def _item(
    classification: str = "behavior_modified",
    *,
    evidence_revision: str | None = None,
) -> BehaviorComparisonItem:
    before = None
    after = None
    if classification == "behavior_added":
        after = _model("Charge card", evidence_revision=evidence_revision or HEAD_SHA)
    elif classification == "behavior_removed":
        before = _model("Charge card", evidence_revision=evidence_revision or BASE_SHA)
    elif classification == "possibly_behavioral":
        before = _model("Charge card", evidence_revision=evidence_revision or BASE_SHA)
        after = _model("Possibly authorize and charge", evidence_revision=HEAD_SHA)
    else:
        before = _model("Charge card", evidence_revision=evidence_revision or BASE_SHA)
        after = _model("Authorize and charge", evidence_revision=HEAD_SHA)
    return create_behavior_comparison_item(
        id=f"item_{classification}",
        title="Checkout behavior",
        classification=classification,
        confidence="low" if classification == "possibly_behavioral" else "high",
        before=before,
        after=after,
        summary="Comparison summary.",
        assumptions=("Payment provider is available.",),
        unresolved_questions=("Are retries enabled?",),
        coverage_notes=("Dynamic callers were not inspected.",),
    )


def _summary(*items: BehaviorComparisonItem) -> BehaviorComparisonSummary:
    return BehaviorComparisonSummary(
        modified_behaviors=sum(
            item.classification == "behavior_modified" for item in items
        ),
        added_behaviors=sum(item.classification == "behavior_added" for item in items),
        removed_behaviors=sum(
            item.classification == "behavior_removed" for item in items
        ),
        uncertain_behaviors=sum(
            item.classification == "possibly_behavioral" for item in items
        ),
    )


def _comparison(
    *items: BehaviorComparisonItem,
    status: str = "complete",
) -> BehaviorComparison:
    return BehaviorComparison(
        id="comparison_checkout",
        repository="shop-service",
        base_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        status=status,
        summary=_summary(*items),
        behaviors=items,
        non_behavioral_summary=("Formatting changes were ignored.",),
        coverage_notes=("Generated sources were unavailable.",),
    )


def _wire(item: BehaviorComparisonItem) -> dict:
    return item.model_dump(mode="json", by_alias=True)


def test_strict_camel_case_wire_roundtrip() -> None:
    comparison = _comparison(_item())
    wire = comparison.model_dump(mode="json", by_alias=True)

    assert wire["schemaVersion"] == 1
    assert wire["baseSha"] == BASE_SHA
    assert wire["summary"]["modifiedBehaviors"] == 1
    assert "textProjection" in wire["behaviors"][0]
    assert "schema_version" not in wire
    assert BehaviorComparison.model_validate_json(json.dumps(wire)) == comparison
    assert "schemaVersion" in BehaviorComparison.model_json_schema(
        by_alias=True
    )["properties"]


@pytest.mark.parametrize(
    ("classification", "diff_status", "before_present", "after_present"),
    [
        ("behavior_modified", "modified", True, True),
        ("behavior_added", "added", False, True),
        ("behavior_removed", "removed", True, False),
        ("possibly_behavioral", "modified", True, True),
    ],
)
def test_factory_supports_every_classification(
    classification: str,
    diff_status: str,
    before_present: bool,
    after_present: bool,
) -> None:
    item = _item(classification)

    assert item.diff.status == diff_status
    assert (item.before is not None) is before_present
    assert (item.after is not None) is after_present


def test_complete_zero_item_and_partial_results_are_valid() -> None:
    zero = _comparison()
    partial = _comparison(_item(), status="partial")

    assert zero.status == "complete"
    assert zero.behaviors == ()
    assert zero.summary.modified_behaviors == 0
    assert partial.status == "partial"
    assert len(partial.behaviors) == 1


def test_factory_projection_is_byte_exact_for_present_and_absent_sides() -> None:
    modified = _item()
    added = _item("behavior_added")

    assert modified.text_projection.before == render_drakon(
        modified.before,
        diff=modified.diff,
        side="before",
    )
    assert modified.text_projection.changes == render_drakon_diff(
        modified.before,
        modified.after,
        diff=modified.diff,
    )
    assert modified.text_projection.after == render_drakon(
        modified.after,
        diff=modified.diff,
        side="after",
    )
    assert added.text_projection.before == ABSENT_BEHAVIOR_TEXT == "<absent>\n"
    assert added.text_projection.after.endswith("\n")
    assert modified.text_projection.before.encode("utf-8") == render_drakon(
        modified.before,
        diff=modified.diff,
        side="before",
    ).encode("utf-8")


def test_item_rejects_classification_diff_status_mismatch() -> None:
    model = _model("Charge card", evidence_revision=BASE_SHA)
    semantic = diff_behavior(model, model)
    projection = {
        "format": "drakon_text_v1",
        "before": render_drakon(model, diff=semantic, side="before"),
        "changes": render_drakon_diff(model, model, diff=semantic),
        "after": render_drakon(model, diff=semantic, side="after"),
    }

    with pytest.raises(ValidationError, match="cannot use no_changes diff"):
        BehaviorComparisonItem(
            id="item_uncertain",
            title="Uncertain checkout",
            classification="possibly_behavioral",
            confidence="low",
            before=model,
            after=model,
            diff=semantic,
            text_projection=projection,
            summary="Impact could not be established.",
        )


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (
            lambda wire: wire.update(before=None),
            "invalid before/after presence",
        ),
        (
            lambda wire: wire["diff"].update(behaviorId="behavior_other"),
            "model ID does not match",
        ),
        (
            lambda wire: wire["diff"].update(targetRevision="0" * 64),
            "model revision does not match",
        ),
        (
            lambda wire: wire["diff"]["changes"][0].update(summary="Fabricated."),
            "semantic diff does not match",
        ),
        (
            lambda wire: wire["textProjection"].update(after="not rendered\n"),
            "text projection does not match",
        ),
    ],
)
def test_item_rejects_bad_status_presence_diff_revision_and_projection(
    mutation,
    message: str,
) -> None:
    wire = _wire(_item())
    mutation(wire)

    with pytest.raises(ValidationError, match=message):
        BehaviorComparisonItem.model_validate(wire)


def test_aggregate_rejects_evidence_outside_base_and_head() -> None:
    item = _item(evidence_revision=OTHER_SHA)

    with pytest.raises(ValidationError, match="evidence revisions"):
        _comparison(item)


def test_aggregate_rejects_bad_counts_duplicate_ids_and_failed_items() -> None:
    item = _item()
    comparison_wire = _comparison(item).model_dump(mode="json", by_alias=True)
    comparison_wire["summary"]["modifiedBehaviors"] = 0
    with pytest.raises(ValidationError, match="does not match"):
        BehaviorComparison.model_validate(comparison_wire)

    duplicate_wire = _comparison(item).model_dump(mode="json", by_alias=True)
    duplicate_wire["behaviors"].append(duplicate_wire["behaviors"][0])
    duplicate_wire["summary"]["modifiedBehaviors"] = 2
    with pytest.raises(ValidationError, match="must be unique"):
        BehaviorComparison.model_validate(duplicate_wire)

    failed_wire = _comparison(item).model_dump(mode="json", by_alias=True)
    failed_wire["status"] = "failed"
    with pytest.raises(ValidationError, match="failed comparison"):
        BehaviorComparison.model_validate(failed_wire)


def test_git_shas_are_exact_lowercase_and_distinct() -> None:
    wire = _comparison().model_dump(mode="json", by_alias=True)
    for base_sha, head_sha in (
        ("A" * 40, HEAD_SHA),
        ("a" * 12, HEAD_SHA),
        (BASE_SHA, BASE_SHA),
    ):
        invalid = {**wire, "baseSha": base_sha, "headSha": head_sha}
        with pytest.raises(ValidationError):
            BehaviorComparison.model_validate(invalid)


def test_comparison_hash_is_deterministic_complete_and_camel_case() -> None:
    comparison = _comparison(_item())
    canonical = canonical_comparison_json(comparison)
    parsed = json.loads(canonical)

    assert canonical == canonical_comparison_json(
        BehaviorComparison.model_validate_json(comparison.model_dump_json(by_alias=True))
    )
    assert compute_comparison_content_sha(comparison) == compute_comparison_content_sha(
        comparison
    )
    assert len(compute_comparison_content_sha(comparison)) == 64
    assert "baseSha" in parsed and "base_sha" not in parsed
    assert "coverageNotes" in parsed
    assert "textProjection" in parsed["behaviors"][0]

    changed = _comparison(_item(), status="partial")
    assert compute_comparison_content_sha(changed) != compute_comparison_content_sha(
        comparison
    )


@pytest.mark.parametrize("invalid", ["1", True, 1.0])
def test_unknown_fields_and_integer_coercion_are_rejected(invalid) -> None:
    wire = _comparison().model_dump(mode="json", by_alias=True)
    with pytest.raises(ValidationError, match="extra"):
        BehaviorComparison.model_validate({**wire, "runId": "not-generic"})

    invalid_schema = {**wire, "schemaVersion": invalid}
    with pytest.raises(ValidationError):
        BehaviorComparison.model_validate(invalid_schema)

    invalid_summary = {
        **wire,
        "summary": {**wire["summary"], "modifiedBehaviors": invalid},
    }
    with pytest.raises(ValidationError):
        BehaviorComparison.model_validate(invalid_summary)
