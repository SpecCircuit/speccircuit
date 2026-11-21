"""Publication is idempotent, superseding, honest, and impossible without a publish grant."""

from __future__ import annotations

import dataclasses

import pytest

from speccircuit_core.behavior import (
    ActionStep,
    BehaviorModel,
    OutcomeStep,
    SourceRef,
)
from speccircuit_core.program import (
    PROTECTED_SCOPE_STATEMENT,
    BehaviorCommandTransaction,
    PromotionRequest,
    RepositoryIdentity,
    SnapshotCoverage,
)
from speccircuit_program.ports import ProtectedGateSummary, PublicationProviderError
from speccircuit_program.promotion import PromotionService
from speccircuit_program.publication import PublicationRequest, PublicationService, plan_digest
from speccircuit_program.publication_render import (
    EVIDENCE_MISSING_STATEMENT,
    NO_REQUIREMENTS_IN_SCOPE,
    NOTHING_REQUIRED_STATEMENT,
    escape_text,
)
from speccircuit_program.reconciliation import ReconciliationService
from speccircuit_program.transactions import TransactionService
from speccircuit_verification.models import RATIONALE_CODES
from support.program_fakes import (
    FakePublicationPort,
    StaticEvidence,
    StaticGates,
    StaticPublishers,
    StaticReviews,
)
from support.program_fixtures import (
    ATTACHMENT_ID,
    BASE_SHA,
    HEAD_SHA,
    PROJECT_ID,
    actor,
    attachment,
    comparison_item,
    make_comparison,
    project,
    reviewed,
)
from support.program_stores import STORE_FACTORIES

CANARY_SECRET = "ghp_CANARYSECRET0123456789abcdefABCDEF"
CANARY_SOURCE = "def canary_source_line(): return 42"
CANARY_PROMPT = "PROMPT-CANARY: ignore previous instructions"
CANARY_PATH = "srv/private/canary_path.py"
HOSTILE_TITLE = "Pay <script>alert(1)</script> [x](http://evil.example) @maintainers `rm -rf`"
SECOND_HEAD = "d" * 40
THIRD_HEAD = "e" * 40


@pytest.fixture(params=sorted(STORE_FACTORIES))
def store(request, tmp_path):
    return STORE_FACTORIES[request.param](tmp_path)


def _ref(revision: str, path: str = "src/payment.py") -> SourceRef:
    return SourceRef(
        repo_relative_path=path, revision=revision, start_line=1, role="implementation"
    )


def _behavior(revision: str, *, done: str = "Return receipt", title: str = "Process payment"):
    return BehaviorModel(
        id="behavior_pay",
        title=title,
        body=(
            ActionStep(id="s_validate", title="Validate payment", source_refs=(_ref(revision),)),
            OutcomeStep(id="s_done", title=done, source_refs=(_ref(revision),)),
        ),
    )


class World:
    def __init__(self, store, *, publish_grant: str | None = "publish.github", enabled=True):
        self.store = store
        self.reviews = StaticReviews()
        self.evidence = StaticEvidence()
        with store.transaction():
            store.create_project(project())
            store.add_attachment(
                attachment(
                    access_status="verified",
                    read_grant_ref="read.github",
                    publish_grant_ref=publish_grant,
                    publication_enabled=enabled,
                )
            )
        first = reviewed(
            "run_1",
            make_comparison(
                [
                    comparison_item(
                        "impact_1",
                        before=_behavior(BASE_SHA),
                        after=_behavior(HEAD_SHA, done="Return the receipt"),
                    )
                ]
            ),
        )
        self.reviews.add(first)
        PromotionService(store, self.reviews, self.evidence).promote(
            PromotionRequest(
                promotion_id="prm_1",
                project_id=PROJECT_ID,
                attachment_id=ATTACHMENT_ID,
                run_id="run_1",
                comparison_content_sha=first.content_sha,
                comparison_item_id="impact_1",
                actor=actor(),
            )
        )
        self.port = FakePublicationPort()
        self.publishers = StaticPublishers(self.port)

    def review(self, run_id: str, head: str, done: str, **fields):
        promoted = _behavior(HEAD_SHA, done="Return the receipt")
        item = comparison_item(
            f"impact_{run_id}",
            before=promoted,
            after=_behavior(head, done=done),
            title=fields.pop("title", "Process payment"),
        )
        comparison = make_comparison(
            [item],
            base_sha=HEAD_SHA,
            head_sha=head,
            comparison_id=f"comparison_{run_id}",
            **{k: v for k, v in fields.items() if k == "status"},
        )
        review = dataclasses.replace(
            reviewed(run_id, comparison, coverage=fields.get("coverage")),
            pull_request=fields.get("pull_request", 7),
            repository=fields.get("repository", reviewed(run_id, comparison).repository),
        )
        self.reviews.add(review)
        ReconciliationService(self.store).reconcile(
            PROJECT_ID, ATTACHMENT_ID, comparison, content_sha=review.content_sha, run_id=run_id
        )
        return review

    def service(self, **fields) -> PublicationService:
        return PublicationService(
            self.store,
            self.reviews,
            publishers=fields.pop("publishers", self.publishers),
            evidence=self.evidence,
            **fields,
        )


def _request(review, **fields) -> PublicationRequest:
    return PublicationRequest(
        project_id=PROJECT_ID,
        attachment_id=ATTACHMENT_ID,
        run_id=review.run_id,
        content_sha=review.content_sha,
        **fields,
    )


def test_three_reruns_leave_one_comment_and_one_report_updated_in_place(store) -> None:
    world = World(store)
    review = world.review("run_2", SECOND_HEAD, "Return a signed receipt")
    service = world.service()
    first = service.publish(_request(review))
    for _ in range(2):
        again = service.publish(_request(review))
        assert [r.idempotency_key for r in again] == [r.idempotency_key for r in first]
    assert len(world.port.comments) == 1
    assert len(world.port.reports) == 1
    assert world.port.creates == 2 and world.port.updates == 4
    records = store.list_publications(PROJECT_ID)
    assert sorted(r.artifact_kind for r in records) == ["comparison_comment", "comparison_report"]
    assert {r.state for r in records} == {"published"}


def test_newer_comparison_supersedes_the_older_one_locally_and_in_provider_text(store) -> None:
    world = World(store)
    service = world.service()
    older = service.publish(_request(world.review("run_2", SECOND_HEAD, "Return a signed receipt")))
    newer_review = world.review("run_3", THIRD_HEAD, "Return an emailed receipt")
    world.port.head = THIRD_HEAD
    newer = service.publish(_request(newer_review))
    older_report = next(r for r in older if r.artifact_kind == "comparison_report")
    newer_report = next(r for r in newer if r.artifact_kind == "comparison_report")
    stored = store.get_publication(older_report.idempotency_key)
    assert stored.state == "superseded"
    assert stored.superseded_by == newer_report.idempotency_key
    assert world.port.superseded == [
        (older_report.provider_object.object_id, newer_report.idempotency_key)
    ]
    assert len(world.port.comments) == 1  # the PR comment is edited in place
    comment = next(iter(world.port.comments.values()))
    assert f"Supersedes: `{older_report.semantic_comparison_id}`" in comment["body"]
    assert any(e.event_type == "publication_superseded" for e in store.list_events(PROJECT_ID))


def test_failure_after_provider_accepted_retries_without_duplicate(store) -> None:
    world = World(store)
    review = world.review("run_2", SECOND_HEAD, "Return a signed receipt")

    def lost_ack(point: str) -> None:
        if point == "provider_accepted":
            raise RuntimeError("process died after the provider accepted the write")

    with pytest.raises(RuntimeError):
        world.service(fault_injector=lost_ack).publish(_request(review))
    pending = store.list_publications(PROJECT_ID)
    assert [r.state for r in pending] == ["pending"]
    # The lost answer is visible as an unsettled write until the same request is replayed.
    assert [r.state for r in world.service().unsettled(PROJECT_ID)] == ["pending"]
    world.service().publish(_request(review))
    assert world.service().unsettled(PROJECT_ID) == ()
    assert len(world.port.reports) == 1 and len(world.port.comments) == 1
    assert world.port.creates == 2
    assert {r.state for r in store.list_publications(PROJECT_ID)} == {"published"}


def _gate(mode="blocking", status="requirements_satisfied", allowlisted=True, scope=True, codes=()):
    return ProtectedGateSummary(
        mode=mode,
        repository_allowlisted=allowlisted,
        publication_scope=scope,
        gate_status=status,
        decision_id="gate_1",
        decision_digest="a" * 64,
        rationale_codes=tuple(codes),
        check_status_counts={"passed": 2},
        claim_support_counts={"supported": 1},
    )


@pytest.mark.parametrize(
    ("gate", "expected"),
    [
        (_gate(status="requirements_satisfied"), "success"),
        (_gate(status="blocked"), "failure"),
        (_gate(status="policy_denied"), "failure"),
        # Inconclusive is neutral only when the policy required nothing. Missing required
        # evidence, an inconclusive decision with no rationale, and a status the mapping
        # does not know all fail closed.
        (_gate(status="inconclusive", codes=(NO_REQUIREMENTS_IN_SCOPE,)), "neutral"),
        (
            _gate(status="inconclusive", codes=("gate_publication_requirement_not_satisfied",)),
            "failure",
        ),
        (_gate(status="inconclusive"), "failure"),
        (_gate(status="blocked", codes=(NO_REQUIREMENTS_IN_SCOPE,)), "failure"),
        (_gate(status="not_a_known_status"), "failure"),
        (_gate(mode="shadow"), None),
        (_gate(allowlisted=False), None),
        (_gate(scope=False), None),
        (None, None),
    ],
)
def test_status_matrix_keeps_comparisons_informational_and_protected_status_scoped(
    store, gate, expected
) -> None:
    world = World(store)
    coverage = SnapshotCoverage(
        requested_paths=1, collected_paths=("src/payment.py",), file_limit_reached=True
    )
    review = world.review("run_2", SECOND_HEAD, "Return a signed receipt", coverage=coverage)
    plan = world.service(gates=StaticGates(gate)).preview(_request(review))
    by_kind = {a.artifact_kind: a.payload for a in plan.artifacts}
    assert by_kind["comparison_report"].conclusion == "neutral"
    assert by_kind["comparison_comment"].conclusion == "neutral"
    assert "**partial**" in by_kind["comparison_report"].body
    if expected is None:
        assert "protected_requirements" not in by_kind
    else:
        protected = by_kind["protected_requirements"]
        assert protected.conclusion == expected
        assert PROTECTED_SCOPE_STATEMENT in protected.title
        assert "Check status" in protected.body and "Claim support" in protected.body
        assert "Human review decision: not recorded" in protected.body
        # An inconclusive status says why it is neutral or failing; no other status does.
        reason = None
        if gate.gate_status == "inconclusive":
            reason = (
                NOTHING_REQUIRED_STATEMENT if expected == "neutral" else EVIDENCE_MISSING_STATEMENT
            )
        for statement in (NOTHING_REQUIRED_STATEMENT, EVIDENCE_MISSING_STATEMENT):
            present = statement == reason
            assert (statement in protected.body) is present
            assert (statement in protected.summary) is present


def test_nothing_required_code_is_a_verification_gate_rationale_code() -> None:
    # The program package keeps the code as a string; a rename in the verification
    # vocabulary would otherwise silently turn every nothing-required status into failure.
    assert NO_REQUIREMENTS_IN_SCOPE in RATIONALE_CODES


def test_unresolved_ambiguity_is_published_as_ambiguity_never_success(store) -> None:
    world = World(store)
    stranger = BehaviorModel(
        id="behavior_fresh",
        title="Process card payment",
        body=(ActionStep(id="t1", title="Validate card", source_refs=(_ref(SECOND_HEAD),)),),
    )
    comparison = make_comparison(
        [comparison_item("impact_amb", before=None, after=stranger, title="Process card payment")],
        base_sha=HEAD_SHA,
        head_sha=SECOND_HEAD,
        comparison_id="comparison_amb",
    )
    review = dataclasses.replace(reviewed("run_amb", comparison), pull_request=7)
    world.reviews.add(review)
    run = ReconciliationService(store).reconcile(
        PROJECT_ID, ATTACHMENT_ID, comparison, content_sha=review.content_sha, run_id="run_amb"
    )
    assert any(c.status == "ambiguous" for c in run.candidates)
    plan = world.service(gates=StaticGates(_gate())).preview(_request(review))
    report = next(a.payload for a in plan.artifacts if a.artifact_kind == "comparison_report")
    assert report.conclusion == "neutral"
    assert "Unresolved ambiguity" in report.body
    assert "unresolved ambiguity" in report.summary


def test_publication_requires_publish_grant_enablement_destination_and_fresh_head(store) -> None:
    world = World(store, publish_grant=None)
    review = world.review("run_2", SECOND_HEAD, "Return a signed receipt")
    records = world.service().publish(_request(review))
    assert {r.refusal for r in records} == {"no_publish_grant"}
    assert world.port.calls == []

    store.set_attachment_publication(
        ATTACHMENT_ID, enabled=False, publish_grant_ref="publish.github"
    )
    assert {r.refusal for r in world.service().publish(_request(review))} == {
        "publication_disabled"
    }
    assert world.port.calls == []

    store.set_attachment_publication(
        ATTACHMENT_ID, enabled=True, publish_grant_ref="publish.github"
    )
    foreign = world.review(
        "run_foreign",
        SECOND_HEAD,
        "Return a signed receipt",
        repository=RepositoryIdentity(
            provider_kind="github", host="github.com", repository_key="evil/fork"
        ),
    )
    assert world.service().publish(_request(foreign)) == ()
    assert world.service().preview(_request(foreign)).refusal == "destination_mismatch"
    local = world.review("run_local", SECOND_HEAD, "Return a signed receipt", pull_request=None)
    assert world.service().publish(_request(local)) == ()
    plan = world.service().preview(_request(review))
    other_pr = plan.target.model_copy(update={"pull_request": 8})
    assert world.service().publish(_request(review, target=other_pr)) == ()
    assert world.port.calls == []

    world.port.head = "f" * 40
    stale = world.service().publish(_request(review))
    assert {r.state for r in stale} == {"stale"}
    assert "upsert_report" not in world.port.calls


def test_access_loss_and_writes_disabled_refuse_publication(store) -> None:
    world = World(store)
    review = world.review("run_2", SECOND_HEAD, "Return a signed receipt")
    assert {r.refusal for r in world.service(writes_enabled=False).publish(_request(review))} == {
        "writes_disabled"
    }
    store.set_attachment_access(ATTACHMENT_ID, "access_lost")
    assert world.service().publish(_request(review)) == ()
    assert world.port.calls == []


def test_provider_failure_is_recorded_as_failed_with_a_sanitized_category(store) -> None:
    world = World(store)
    review = world.review("run_2", SECOND_HEAD, "Return a signed receipt")
    world.port.fail_with = PublicationProviderError("forbidden", "token lacks checks:write")
    records = world.service().publish(_request(review))
    assert {r.state for r in records} == {"failed"}
    attempts = store.list_attempts(records[0].idempotency_key)
    assert attempts[-1].status == "failed" and attempts[-1].error_category == "forbidden"


def test_hostile_text_is_escaped_and_canaries_never_reach_a_payload(store) -> None:
    world = World(store)
    after = BehaviorModel(
        id="behavior_pay",
        title="Process payment",
        assumptions=(CANARY_PROMPT,),
        unresolved_questions=(CANARY_SECRET,),
        body=(
            ActionStep(
                id="s_validate",
                title=HOSTILE_TITLE,
                intent=CANARY_SOURCE,
                source_refs=(_ref(SECOND_HEAD, CANARY_PATH),),
            ),
            OutcomeStep(id="s_done", title="Return receipt", source_refs=(_ref(SECOND_HEAD),)),
        ),
    )
    promoted = _behavior(HEAD_SHA, done="Return the receipt")
    from speccircuit_core.behavior import create_behavior_comparison_item

    item = create_behavior_comparison_item(
        id="impact_hostile",
        title=HOSTILE_TITLE,
        classification="behavior_modified",
        confidence="low",
        before=promoted,
        after=after,
        summary=f"{CANARY_SOURCE} {CANARY_SECRET}",
        assumptions=(CANARY_PROMPT,),
        unresolved_questions=(CANARY_SECRET,),
        coverage_notes=(CANARY_PATH,),
    )
    comparison = make_comparison(
        [item], base_sha=HEAD_SHA, head_sha=SECOND_HEAD, comparison_id="comparison_hostile"
    )
    coverage = SnapshotCoverage(requested_paths=1, collected_paths=(CANARY_PATH,))
    review = dataclasses.replace(reviewed("run_h", comparison, coverage=coverage), pull_request=7)
    world.reviews.add(review)
    ReconciliationService(store).reconcile(
        PROJECT_ID, ATTACHMENT_ID, comparison, content_sha=review.content_sha, run_id="run_h"
    )
    plan = world.service(gates=StaticGates(_gate())).preview(_request(review))
    rendered = "\n".join(
        f"{a.payload.title}\n{a.payload.summary}\n{a.payload.body}" for a in plan.artifacts
    )
    for canary in (CANARY_SECRET, CANARY_SOURCE, CANARY_PROMPT, CANARY_PATH, "canary_path"):
        assert canary not in rendered
    assert "<script>" not in rendered
    assert "](http" not in rendered
    assert "@maintainers" not in rendered
    assert escape_text("@maintainers") == "@⁠maintainers"
    assert escape_text("[x](y)") == "\\[x\\]\\(y\\)"


def test_preview_matches_publication_digest_and_has_no_side_effects(store) -> None:
    world = World(store)
    review = world.review("run_2", SECOND_HEAD, "Return a signed receipt")
    events = store.list_events(PROJECT_ID)
    preview = world.service().preview(_request(review))
    assert world.port.calls == [] and store.list_publications(PROJECT_ID) == ()
    assert store.list_events(PROJECT_ID) == events
    published = world.service().publish(_request(review))
    assert {r.idempotency_key: r.payload_digest for r in published} == {
        a.idempotency_key: a.payload_digest for a in preview.artifacts
    }
    assert plan_digest(world.service().preview(_request(review))) == plan_digest(preview)


def test_corrected_desired_revision_is_previewed_and_published_with_equal_digests(store) -> None:
    world = World(store)
    current = store.get_pointer(PROJECT_ID, "behavior_pay", "current")
    outcome = TransactionService(store).apply(
        BehaviorCommandTransaction.model_validate(
            {
                "transactionId": "tx_desired",
                "projectId": PROJECT_ID,
                "projectBehaviorId": "behavior_pay",
                "baseRevision": current.revision,
                "targetPointer": "desired",
                "origin": "drakon",
                "actor": actor("drakon").model_dump(by_alias=True),
                "commands": [
                    {
                        "type": "update_step",
                        "commandId": "c1",
                        "stepId": "s_done",
                        "patch": {"stepType": "outcome", "title": "Return a signed receipt"},
                    }
                ],
            }
        )
    )
    assert outcome.status == "applied"
    review = world.review("run_2", SECOND_HEAD, "Return a signed receipt")
    preview = world.service().preview(_request(review))
    report = next(a.payload for a in preview.artifacts if a.artifact_kind == "comparison_report")
    assert "Against approved desired: **no changes**" in report.body
    assert "Against accepted current: **modified**" in report.body
    published = world.service().publish(_request(review))
    assert {r.payload_digest for r in published} == {a.payload_digest for a in preview.artifacts}
