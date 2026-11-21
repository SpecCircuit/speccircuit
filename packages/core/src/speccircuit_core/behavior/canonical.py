"""Deterministic canonicalization, ID assignment, and semantic revision hashing."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from .models import (
    ActionDraftStep,
    BehaviorDraft,
    BehaviorDraftStep,
    BehaviorModel,
    CallDraftStep,
    DecisionDraftStep,
    LoopDraftStep,
    OutcomeDraftStep,
)

_NON_SEMANTIC_FIELDS = frozenset(
    {
        "revision",
        "source_refs",
        "sourceRefs",
        "confidence",
        "evidence",
        "layout",
        "viewport",
        "key",
    }
)


def _without_nonsemantic(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _without_nonsemantic(item)
            for key, item in value.items()
            if key not in _NON_SEMANTIC_FIELDS
        }
    if isinstance(value, (list, tuple)):
        return [_without_nonsemantic(item) for item in value]
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def canonical_behavior_json(model: BehaviorModel) -> str:
    """Return canonical semantic JSON, excluding annotations and derived revision.

    IDs and acceptance criteria remain in the payload because they are semantic identity
    and obligations. Evidence, confidence, layout-like fields, and revision do not.
    """

    return _canonical_json(
        _without_nonsemantic(model.model_dump(mode="json", by_alias=True))
    )


def compute_behavior_revision(model: BehaviorModel) -> str:
    """Return the lowercase SHA-256 digest of canonical semantic UTF-8 JSON."""

    return hashlib.sha256(canonical_behavior_json(model).encode("utf-8")).hexdigest()


def _stable_id(prefix: str, value: Any) -> str:
    digest = hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()
    return f"{prefix}_{digest[:24]}"


def _draft_semantics(draft: BehaviorDraft | BehaviorDraftStep) -> Any:
    return _without_nonsemantic(draft.model_dump(mode="json", by_alias=True))


def deterministic_behavior_id(draft: BehaviorDraft) -> str:
    """Derive a PR-independent behavior ID from the complete draft semantics."""

    return _stable_id("behavior", {"schemaVersion": 1, "draft": _draft_semantics(draft)})


def materialize_draft_step(
    draft: BehaviorDraftStep,
    *,
    behavior_id: str,
    seed: str,
    path: str,
):
    """Assign deterministic IDs to a draft subtree.

    Draft IDs use a structural path and semantic content. Inserted subtrees additionally
    use their transaction's base revision and command ID as ``seed``. Exact retries are
    stable while another base revision or changed content cannot reuse an identity.
    """

    step_id = _stable_id(
        "step",
        {
            "behavior_id": behavior_id,
            "seed": seed,
            "path": path,
            "step": _draft_semantics(draft),
        },
    )
    common = {
        "id": step_id,
        "source_refs": draft.source_refs,
        "confidence": draft.confidence,
        "acceptance_criteria": draft.acceptance_criteria,
    }
    if isinstance(draft, ActionDraftStep):
        from .models import ActionStep

        return ActionStep(
            **common,
            title=draft.title,
            intent=draft.intent,
            invariants=draft.invariants,
        )
    if isinstance(draft, DecisionDraftStep):
        from .models import DecisionStep

        return DecisionStep(
            **common,
            question=draft.question,
            yes=tuple(
                materialize_draft_step(
                    child,
                    behavior_id=behavior_id,
                    seed=seed,
                    path=f"{path}/yes/{index}",
                )
                for index, child in enumerate(draft.yes)
            ),
            no=tuple(
                materialize_draft_step(
                    child,
                    behavior_id=behavior_id,
                    seed=seed,
                    path=f"{path}/no/{index}",
                )
                for index, child in enumerate(draft.no)
            ),
        )
    if isinstance(draft, LoopDraftStep):
        from .models import LoopStep

        return LoopStep(
            **common,
            title=draft.title,
            condition=draft.condition,
            body=tuple(
                materialize_draft_step(
                    child,
                    behavior_id=behavior_id,
                    seed=seed,
                    path=f"{path}/body/{index}",
                )
                for index, child in enumerate(draft.body)
            ),
            max_iterations=draft.max_iterations,
        )
    if isinstance(draft, CallDraftStep):
        from .models import CallStep

        return CallStep(**common, title=draft.title, behavior_ref=draft.behavior_ref)
    if isinstance(draft, OutcomeDraftStep):
        from .models import OutcomeStep

        return OutcomeStep(**common, title=draft.title, outcome_kind=draft.outcome_kind)
    raise TypeError(f"unsupported draft step: {type(draft).__name__}")


def canonicalize_behavior_draft(
    draft: BehaviorDraft,
    *,
    behavior_id: str | None = None,
) -> BehaviorModel:
    """Validate and turn a draft into canonical product-owned state.

    If an established product identity is supplied it is preserved. Otherwise identity is
    deterministically derived from draft semantics, never from a PR number or model output.
    """

    draft = BehaviorDraft.model_validate(draft)
    canonical_id = behavior_id or deterministic_behavior_id(draft)
    body = tuple(
        materialize_draft_step(
            step,
            behavior_id=canonical_id,
            seed="draft",
            path=f"body/{index}",
        )
        for index, step in enumerate(draft.body)
    )
    return BehaviorModel(
        id=canonical_id,
        title=draft.title,
        description=draft.description,
        abstraction_level=draft.abstraction_level,
        body=body,
        assumptions=draft.assumptions,
        unresolved_questions=draft.unresolved_questions,
    )


def rebuild_behavior(model: BehaviorModel, **updates: Any) -> BehaviorModel:
    """Revalidate a changed model and recompute revision rather than trusting ``model_copy``."""

    data = model.model_dump(mode="python", exclude={"revision"})
    data.update(updates)
    return BehaviorModel.model_validate(data)
