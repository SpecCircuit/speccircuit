import assert from "node:assert/strict";
import { performance } from "node:perf_hooks";
import { renderToStaticMarkup } from "react-dom/server";
import {
  BehaviorComparisonEnvelopeSchema,
  BehaviorComparisonSummarySchema,
  BehaviorModelSchema,
  PipelineStepSchema,
  ReviewFeedbackEnvelopeSchema,
  ReviewFeedbackSubmissionSchema,
  SemanticDiffSchema,
} from "../src/api/schemas.ts";
import { api } from "../src/api/client.ts";
import { BehaviorDiagram } from "../src/components/BehaviorDiagram.tsx";
import { DIAGRAM_THEME, DIAGRAM_THEMES } from "../src/config.ts";
import { Pipeline, artifactFailure } from "../src/components/Pipeline.tsx";
import {
  DIAGRAM_LAYOUT,
  compactPresentationLabel,
  compileBehaviorDiagramLayout,
  scaledDiagramDimensions,
} from "../src/components/behaviorDiagramLayout.ts";
import {
  BehaviorTextFallback,
  TextualBehaviorReview,
  feedbackSubmissionFor,
  projectionForMode,
} from "../src/components/TextualBehaviorReview.tsx";
import {
  behaviorComparisonRefetchInterval,
  selectBehaviorReviewRun,
} from "../src/pullRequests.ts";
import {
  CheckGateDecisionSchema,
  ClaimSupportAssessmentSchema,
  VerificationEvidenceSummarySchema,
  VerificationOverlaySchema,
  VerificationTargetSchema,
  VerificationTextProjectionSchema,
} from "../src/api/schemas.ts";
import {
  CHECK_STATE_LABELS,
  CLAIM_STATE_LABELS,
  GATE_STATE_LABELS,
  indexVerificationOverlay,
  insertionCommandForAnchor,
  markerStates,
  overlayAppliesTo,
  stateLabel,
} from "../src/components/verificationOverlay.ts";
import { VerificationInspector } from "../src/components/VerificationInspector.tsx";
import {
  TruncatedReviewUnits,
  reviewGaps,
  reviewProfileSummary,
  truncatedReviewUnits,
  withheldFindings,
} from "../src/components/TruncatedReviewUnits.tsx";
import { readFileSync } from "node:fs";
import path from "node:path";
import {
  HealthWithVerificationSchema,
  VerificationCancelResponseSchema,
  VerificationEvidenceStreamSchema,
  VerificationTextResponseSchema,
  VerificationViewSchema,
} from "../src/api/schemas.ts";
import {
  ATTEMPT_LABELS,
  GATE_LABELS,
  VIEW_STATE_LABELS,
  VerificationPanel,
  hasLiveAttempt,
} from "../src/components/VerificationPanel.tsx";
import { verificationStepLabel } from "../src/components/Pipeline.tsx";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AttentionSchema } from "../src/api/schemas.ts";
import {
  AttentionDialogBody,
  RunAttentionBanner,
  attentionDialogDescription,
  attentionDialogTitle,
  attentionTitle,
} from "../src/components/RunAttentionBanner.tsx";
import { FindingSchema } from "../src/api/schemas.ts";
import { isFoundPrecedent } from "../src/citations.ts";
import {
  Findings,
  ReviewGaps,
  WithheldFindings,
  findingSummary,
  sortFindingsBySeverity,
} from "../src/components/Findings.tsx";
import { findBehaviorStep, overlayForItem } from "../src/components/TextualBehaviorReview.tsx";

async function main() {
const BASE_SHA = "a".repeat(40);
const HEAD_A = "b".repeat(40);
const HEAD_B = "c".repeat(40);
const CONTENT_SHA = "d".repeat(64);
const BEFORE_REVISION = "e".repeat(64);
const AFTER_REVISION = "f".repeat(64);

function counts(modified = 0) {
  return {
    modifiedBehaviors: modified,
    addedBehaviors: 0,
    removedBehaviors: 0,
    uncertainBehaviors: 0,
  };
}

const projection = {
  format: "drakon_text_v1",
  before: "before text",
  changes: "changed <script>alert(\"x\")</script>",
  after: "after text",
};

const common = (id) => ({
  id,
  sourceRefs: [],
  confidence: "high",
  acceptanceCriteria: [],
});

const action = (id, title, revision = HEAD_A) => ({
  ...common(id),
  sourceRefs: [{
    repoRelativePath: "src/checkout.ts",
    revision,
    startLine: 12,
    endLine: 18,
    symbol: "authorizePayment",
    role: "implementation",
    note: "Authorization implementation.",
  }],
  acceptanceCriteria: ["Authorization succeeds before capture."],
  type: "action",
  title,
  intent: "Authorize the order total with the payment gateway.",
  invariants: ["The order is not captured before authorization succeeds."],
});

const outcome = (id, title, outcomeKind) => ({
  ...common(id),
  type: "outcome",
  title,
  outcomeKind,
});

const call = {
  ...common("step_charge_gateway"),
  type: "call",
  title: "Charge gateway",
  behaviorRef: "behavior_charge",
};

const loop = {
  ...common("loop_retry"),
  type: "loop",
  title: "Retry transient failure",
  condition: "the gateway remains unavailable",
  body: [
    {
      ...common("decision_retryable"),
      type: "decision",
      question: "Failure retryable?",
      yes: [call],
      no: [outcome("step_retry_failed", "Stop retrying", "failure")],
    },
    outcome("step_retry_done", "Continue after recovery", "success"),
  ],
  maxIterations: 3,
};

const behavior = (revision, title, side) => ({
  schemaVersion: 1,
  id: "behavior_checkout",
  title: "Checkout",
  description: "Authorize payment before confirming an order.",
  abstractionLevel: "system behavior",
  revision,
  body: [
    action("step_authorize_payment", title, side === "before" ? BASE_SHA : HEAD_A),
    {
      ...common("decision_authorized"),
      type: "decision",
      question: "Payment <authorized>?",
      yes: [loop],
      no: side === "before"
        ? [outcome("step_denied", "Return authorization failure", "failure")]
        : [],
    },
    ...(side === "after"
      ? [outcome("step_receipt", "Return <script>receipt</script>", "return")]
      : []),
  ],
  assumptions: ["The payment gateway is reachable."],
  unresolvedQuestions: [],
});

const comparison = {
  schemaVersion: 1,
  id: "comparison-one",
  origin: "git_revision_comparison",
  repository: "example/repository",
  baseSha: BASE_SHA,
  headSha: HEAD_A,
  status: "complete",
  summary: counts(1),
  behaviors: [
    {
      id: "checkout",
      title: "Checkout",
      classification: "behavior_modified",
      confidence: "high",
      before: behavior(BEFORE_REVISION, "Authorize payment", "before"),
      after: behavior(AFTER_REVISION, "Authorize payment once", "after"),
      diff: {
        behaviorId: "behavior_checkout",
        baseRevision: BEFORE_REVISION,
        targetRevision: AFTER_REVISION,
        status: "modified",
        changes: [
          {
            type: "behavior_changed",
            fields: [{ field: "description", before: "Old metadata", after: "New metadata" }],
            summary: "Changed behavior metadata.",
          },
          {
            type: "step_changed",
            stepId: "step_authorize_payment",
            fields: [
              {
                field: "title",
                before: "Authorize payment",
                after: "Authorize payment once",
              },
            ],
            summary: "Changed step step_authorize_payment fields: title.",
          },
          {
            type: "step_moved",
            stepId: "step_charge_gateway",
            from: { kind: "decision_yes", decisionId: "decision_retryable" },
            to: { kind: "decision_yes", decisionId: "decision_retryable" },
            fromIndex: 0,
            toIndex: 1,
            summary: "Moved Charge gateway within the retry loop.",
          },
          {
            type: "step_removed",
            stepId: "step_denied",
            location: { kind: "decision_no", decisionId: "decision_authorized" },
            index: 0,
            summary: "Removed authorization failure outcome.",
          },
          {
            type: "step_added",
            stepId: "step_receipt",
            location: { kind: "behavior_body" },
            index: 2,
            summary: "Added receipt outcome.",
          },
        ],
      },
      textProjection: projection,
      summary: "Checkout behavior changed.",
      assumptions: ["The feature flag is enabled."],
      unresolvedQuestions: ["Does this apply to guests?"],
      coverageNotes: ["The payment adapter was inspected."],
    },
  ],
  nonBehavioralSummary: ["Formatting-only edits were ignored."],
  coverageNotes: ["Generated files were unavailable."],
};

const envelope = BehaviorComparisonEnvelopeSchema.parse({
  state: "available",
  runId: "run-current",
  comparison,
});
const { diff: _omittedDiff, ...itemWithoutDiff } = comparison.behaviors[0];
assert.throws(() =>
  BehaviorComparisonEnvelopeSchema.parse({
    state: "available",
    runId: "run-current",
    comparison: {
      ...comparison,
      behaviors: [itemWithoutDiff],
    },
  }),
);
assert.throws(() =>
  BehaviorComparisonSummarySchema.parse({
    comparison_id: "comparison-one",
    content_sha: "not-a-sha",
    base_sha: BASE_SHA,
    head_sha: HEAD_A,
    status: "complete",
    item_count: 0,
    counts: {
      modified_behaviors: 0,
      added_behaviors: 0,
      removed_behaviors: 0,
      uncertain_behaviors: 0,
    },
    schema_version: 1,
    format: "drakon_text_v1",
  }),
);

assert.equal(projectionForMode(projection, "before"), "before text");
assert.equal(projectionForMode(projection, "changes"), projection.changes);
assert.equal(projectionForMode(projection, "after"), "after text");
const textMarkup = renderToStaticMarkup(
  <BehaviorTextFallback mode="changes" projection={projection} />,
);
assert.match(textMarkup, /^<pre/);
assert.match(textMarkup, /changed &lt;script&gt;alert/);
assert.doesNotMatch(textMarkup, /changed <script>/);

const markup = renderToStaticMarkup(
  <TextualBehaviorReview envelope={envelope} runId="run-current" />,
);
assert.match(markup, /aria-label="Review view"[\s\S]*?aria-pressed="true"><span>Diagram<\/span>/);
assert.match(markup, /aria-label="Projection mode"[\s\S]*?aria-pressed="true"><span>Changes<\/span>/);
assert.match(markup, /Graphical behavior changes/);
assert.match(markup, /data-node-kind="action"/);
assert.match(markup, /data-node-kind="decision"/);
assert.match(markup, /data-node-kind="loop"/);
assert.match(markup, /data-node-kind="call"/);
assert.match(markup, /data-node-kind="outcome"/);
assert.match(markup, /data-branch="yes"[^>]*>Yes<\/div>/);
assert.match(markup, /data-branch="no"[^>]*>No<\/div>/);
assert.match(markup, /No steps on this branch/);
assert.match(markup, /aria-label="Diagram zoom"/);
assert.match(markup, /aria-pressed="true"[^>]*>100%<\/button>/);
assert.match(markup, /<aside class="behavior-diagram__inspector"/);
assert.match(markup, /<h4>Step details<\/h4>/);
assert.match(markup, /Revision-qualified source refs/);
assert.match(markup, /src\/checkout\.ts:12-18 @ b{40}/);
assert.match(markup, /Authorization succeeds before capture/);
assert.match(markup, /The order is not captured before authorization succeeds/);
assert.match(markup, /class="behavior-diagram__connector behavior-diagram__connector--down behavior-diagram__connector--arrow"/);
assert.match(markup, /class="behavior-diagram__connector behavior-diagram__connector--left behavior-diagram__connector--arrow"/);
assert.match(markup, /aria-hidden="true"/);
assert.match(markup, /Payment &lt;authorized&gt;\?/);
assert.match(markup, /Return &lt;script&gt;receipt&lt;\/script&gt;/);
assert.doesNotMatch(markup, /<script>/);
assert.doesNotMatch(markup, /<canvas/i);
assert.doesNotMatch(markup, /<svg/i);
assert.match(markup, /data-change-status="changed"/);
assert.match(markup, /data-change-status="moved"/);
assert.match(markup, /data-change-status="removed"/);
assert.match(markup, /data-change-status="added"/);
assert.match(markup, /Changed behavior metadata/);
assert.match(markup, /Generated by/);
assert.match(markup, /<h4>Coverage notes<\/h4>/);

const feedbackEnvelope = ReviewFeedbackEnvelopeSchema.parse({
  schemaVersion: 1,
  runId: "run-current",
  comparisonId: comparison.id,
  comparisonContentSha: CONTENT_SHA,
  baseSha: BASE_SHA,
  headSha: HEAD_A,
  feedback: [{
    schemaVersion: 1,
    id: "feedback_saved",
    runId: "run-current",
    comparisonId: comparison.id,
    comparisonContentSha: CONTENT_SHA,
    baseSha: BASE_SHA,
    headSha: HEAD_A,
    behaviorReviewId: "checkout",
    verdict: "partially_correct",
    correction: "Also report the changed retry limit.",
    comment: "The authorization change was helpful.",
    createdAt: "2026-08-01T12:30:00Z",
  }],
});
const feedbackMarkup = renderToStaticMarkup(
  <TextualBehaviorReview
    comparisonContentSha={CONTENT_SHA}
    envelope={envelope}
    feedback={{ envelope: feedbackEnvelope, onSubmit: () => {} }}
    runId="run-current"
  />,
);
for (const label of [
  "Helpful and correct",
  "Partially correct",
  "Incorrect",
  "Missed behavior",
  "False positive",
]) {
  assert.match(feedbackMarkup, new RegExp(label));
}
assert.match(feedbackMarkup, /Reviewer feedback/);
assert.match(feedbackMarkup, /Saved feedback/);
assert.match(feedbackMarkup, /For Checkout/);
assert.match(feedbackMarkup, /Correction:<\/b> Also report the changed retry limit/);
assert.match(feedbackMarkup, /Comment:<\/b> The authorization change was helpful/);
assert.match(feedbackMarkup, /disabled[^>]*>[\s\S]*?Save feedback/);
const staleFeedbackMarkup = renderToStaticMarkup(
  <TextualBehaviorReview
    comparisonContentSha={"0".repeat(64)}
    envelope={envelope}
    feedback={{ envelope: feedbackEnvelope, onSubmit: () => {} }}
    runId="run-current"
  />,
);
assert.match(staleFeedbackMarkup, /The comparison changed/);
assert.doesNotMatch(staleFeedbackMarkup, /Save feedback/);

const feedbackSubmission = ReviewFeedbackSubmissionSchema.parse(
  feedbackSubmissionFor(feedbackEnvelope, {
    verdict: "missed_behavior",
    behaviorReviewId: "checkout",
    correction: "  Include guest checkout.  ",
    comment: "   ",
  }),
);
assert.deepEqual(feedbackSubmission, {
  schemaVersion: 1,
  comparisonId: comparison.id,
  comparisonContentSha: CONTENT_SHA,
  baseSha: BASE_SHA,
  headSha: HEAD_A,
  behaviorReviewId: "checkout",
  verdict: "missed_behavior",
  correction: "Include guest checkout.",
});
assert.throws(() => ReviewFeedbackEnvelopeSchema.parse({
  ...feedbackEnvelope,
  feedback: [{ ...feedbackEnvelope.feedback[0], runId: "another-run" }],
}));

const originalFetch = globalThis.fetch;
let submittedRequest;
globalThis.fetch = async (path, init) => {
  submittedRequest = { path, init };
  return new Response(JSON.stringify(feedbackEnvelope), {
    status: 201,
    headers: { "Content-Type": "application/json" },
  });
};
assert.deepEqual(
  await api.submitBehaviorFeedback("run/current", feedbackSubmission),
  feedbackEnvelope,
);
assert.equal(
  submittedRequest.path,
  "/api/runs/run%2Fcurrent/behavior-comparison/feedback",
);
assert.equal(submittedRequest.init.method, "POST");
assert.equal(submittedRequest.init.headers["Content-Type"], "application/json");
assert.deepEqual(JSON.parse(submittedRequest.init.body), feedbackSubmission);
globalThis.fetch = originalFetch;

const parsedBefore = BehaviorModelSchema.parse(comparison.behaviors[0].before);
const parsedAfter = BehaviorModelSchema.parse(comparison.behaviors[0].after);

const layoutModel = (body, id = "behavior_layout_test") => BehaviorModelSchema.parse({
  schemaVersion: 1,
  id,
  title: "Layout test",
  description: null,
  abstractionLevel: null,
  revision: AFTER_REVISION,
  body,
  assumptions: [],
  unresolvedQuestions: [],
});
const shallowModel = layoutModel([{
  ...common("decision_root"),
  type: "decision",
  question: "Proceed?",
  yes: [action("step_yes", "Primary path")],
  no: [action("step_no", "Alternate path")],
}]);
const nestedModel = layoutModel([{
  ...common("decision_root"),
  type: "decision",
  question: "Proceed?",
  yes: [{
    ...common("decision_nested"),
    type: "decision",
    question: "Nested choice?",
    yes: [action("step_nested_yes", "Continue primary")],
    no: [action("step_nested_no", "Nested alternate")],
  }],
  no: [action("step_no", "Outer alternate")],
}]);
const shallowLayout = compileBehaviorDiagramLayout(shallowModel);
const nestedLayout = compileBehaviorDiagramLayout(nestedModel);
assert.deepEqual(nestedLayout, compileBehaviorDiagramLayout(nestedModel));
assert.deepEqual(scaledDiagramDimensions(nestedLayout, 75), {
  height: nestedLayout.height * 0.75,
  width: nestedLayout.width * 0.75,
});
assert.deepEqual(scaledDiagramDimensions(nestedLayout, 125), {
  height: nestedLayout.height * 1.25,
  width: nestedLayout.width * 1.25,
});
const rootNode = nestedLayout.nodes.find((node) => node.stepId === "decision_root");
const nestedYesNode = nestedLayout.nodes.find((node) => node.stepId === "decision_nested");
const outerNoNode = nestedLayout.nodes.find((node) => node.stepId === "step_no");
assert.ok(rootNode && nestedYesNode && outerNoNode);
assert.equal(rootNode.x + rootNode.width / 2, nestedYesNode.x + nestedYesNode.width / 2);
assert.ok(outerNoNode.x > rootNode.x + rootNode.width);
assert.ok(nestedLayout.width > shallowLayout.width);
assert.ok(nestedLayout.nodes.every((node) => node.width >= DIAGRAM_LAYOUT.minimumNodeWidth));
assert.ok(nestedLayout.segments.every((segment) => segment.x1 === segment.x2 || segment.y1 === segment.y2));
assert.ok(nestedLayout.segments.some((segment) => segment.arrow === "end"));
for (let first = 0; first < nestedLayout.nodes.length; first += 1) {
  for (let second = first + 1; second < nestedLayout.nodes.length; second += 1) {
    const a = nestedLayout.nodes[first];
    const b = nestedLayout.nodes[second];
    const overlaps = a.x < b.x + b.width
      && a.x + a.width > b.x
      && a.y < b.y + b.height
      && a.y + a.height > b.y;
    assert.equal(overlaps, false, `${a.stepId} overlaps ${b.stepId}`);
  }
}

const emptyLayout = compileBehaviorDiagramLayout(layoutModel([{
  ...common("decision_empty"),
  type: "decision",
  question: "Optional work?",
  yes: [],
  no: [action("step_nonempty", "Skip optional work")],
}], "behavior_empty_layout"));
assert.equal(emptyLayout.placeholders.length, 1);
assert.equal(emptyLayout.placeholders[0].branch, "yes");

const loopLayout = compileBehaviorDiagramLayout(layoutModel([
  {
    ...common("loop_layout"),
    type: "loop",
    title: "Retry request",
    condition: "request can be retried",
    body: [action("step_loop_body", "Send request")],
    maxIterations: 2,
  },
  outcome("step_after_loop", "Continue after loop", "success"),
], "behavior_loop_layout"));
assert.equal(loopLayout.loopRails.length, 1);
assert.match(loopLayout.loopRails[0].fullLabel, /request can be retried/);
assert.ok(loopLayout.loopRails[0].visibleLabel.length <= DIAGRAM_LAYOUT.loopRailLabelLimit);
assert.equal(loopLayout.loopRails[0].height, DIAGRAM_LAYOUT.loopRailHeight);
assert.ok(loopLayout.segments.some((segment) => segment.id === "segment:loop_layout:return-up"));
assert.ok(loopLayout.segments.some(
  (segment) => segment.id === "segment:loop_layout:return-in" && segment.arrow === "end",
));
const bodyNode = loopLayout.nodes.find((node) => node.stepId === "step_loop_body");
const afterLoopNode = loopLayout.nodes.find((node) => node.stepId === "step_after_loop");
assert.ok(bodyNode && afterLoopNode && afterLoopNode.y > bodyNode.y + bodyNode.height);

function assertLayoutQuality(layout) {
  const rectangles = [
    ...layout.nodes,
    ...layout.branchLabels,
    ...layout.placeholders,
    ...layout.loopRails,
  ];
  for (const rectangle of rectangles) {
    assert.ok(rectangle.x >= 0 && rectangle.y >= 0, `${rectangle.id} starts outside the stage`);
    assert.ok(
      rectangle.x + rectangle.width <= layout.width
        && rectangle.y + rectangle.height <= layout.height,
      `${rectangle.id} exceeds stage bounds`,
    );
  }
  for (const segment of layout.segments) {
    assert.ok(segment.x1 >= 0 && segment.x1 <= layout.width);
    assert.ok(segment.x2 >= 0 && segment.x2 <= layout.width);
    assert.ok(segment.y1 >= 0 && segment.y1 <= layout.height);
    assert.ok(segment.y2 >= 0 && segment.y2 <= layout.height);
    assert.ok(segment.x1 === segment.x2 || segment.y1 === segment.y2);
  }
  for (let first = 0; first < layout.nodes.length; first += 1) {
    for (let second = first + 1; second < layout.nodes.length; second += 1) {
      const a = layout.nodes[first];
      const b = layout.nodes[second];
      const overlaps = a.x < b.x + b.width
        && a.x + a.width > b.x
        && a.y < b.y + b.height
        && a.y + a.height > b.y;
      assert.equal(overlaps, false, `${a.stepId} overlaps ${b.stepId}`);
    }
  }
}
for (const layout of [shallowLayout, nestedLayout, emptyLayout, loopLayout, compileBehaviorDiagramLayout(parsedAfter)]) {
  assertLayoutQuality(layout);
}

// Exercise a review-sized graph without pretending SSR can measure browser frame rate.
const largeNodeCount = 120;
const largeModel = layoutModel(
  Array.from({ length: largeNodeCount }, (_, index) =>
    action(`step_large_${index + 1}`, `Large semantic node ${index + 1}`)),
  "behavior_large_graph",
);
const largeLayoutStarted = performance.now();
const largeLayout = compileBehaviorDiagramLayout(largeModel);
const repeatedLargeLayout = compileBehaviorDiagramLayout(largeModel);
const largeLayoutElapsed = performance.now() - largeLayoutStarted;
assert.ok(
  largeLayoutElapsed < 5_000,
  `two 120-node layouts exceeded the generous 5s ceiling: ${largeLayoutElapsed}ms`,
);
assert.equal(largeLayout.nodes.length, largeNodeCount);
assert.deepEqual(repeatedLargeLayout, largeLayout);
assertLayoutQuality(largeLayout);

const largeDiff = SemanticDiffSchema.parse({
  behaviorId: largeModel.id,
  baseRevision: largeModel.revision,
  targetRevision: largeModel.revision,
  status: "no_changes",
  changes: [],
});
const largeMarkup = renderToStaticMarkup(
  <BehaviorDiagram before={largeModel} after={largeModel} diff={largeDiff} mode="after" />,
);
const nodeControls = [...largeMarkup.matchAll(
  /<button aria-controls="([^"]+)" aria-label="Action: Large semantic node \d+" aria-pressed="(true|false)"/g,
)];
assert.equal(nodeControls.length, largeNodeCount);
assert.equal(new Set(nodeControls.map((match) => match[1])).size, 1);
assert.equal(nodeControls.filter((match) => match[2] === "true").length, 1);
assert.equal(nodeControls[0][2], "true");
assert.equal(nodeControls.at(-1)[2], "false");
const largeInspectorId = nodeControls[0][1];
assert.match(
  largeMarkup,
  new RegExp(`<aside class="behavior-diagram__inspector" id="${largeInspectorId}" aria-live="polite">[\\s\\S]*Large semantic node 1`),
);
assert.match(largeMarkup, /Revision-qualified source refs/);
assert.match(largeMarkup, /src\/checkout\.ts:12-18 @ b{40}/);
assert.doesNotMatch(largeMarkup, /<canvas/i);
assert.doesNotMatch(largeMarkup, /<svg/i);

// The dependency-free harness cannot click, but it can run the validated API artifact
// through the complete review wrapper and prove both selectable diagrams are present.
const largeBeforeModel = BehaviorModelSchema.parse({
  ...largeModel,
  revision: BEFORE_REVISION,
  body: Array.from({ length: largeNodeCount }, (_, index) =>
    action(
      `step_large_${index + 1}`,
      index === 0 ? "Prior large semantic node 1" : `Large semantic node ${index + 1}`,
      BASE_SHA,
    )),
});
const largeReviewDiff = SemanticDiffSchema.parse({
  behaviorId: largeModel.id,
  baseRevision: largeBeforeModel.revision,
  targetRevision: largeModel.revision,
  status: "modified",
  changes: [{
    type: "step_changed",
    stepId: "step_large_1",
    fields: [{ field: "title", before: "Prior large semantic node 1", after: "Large semantic node 1" }],
    summary: "Changed the first large-graph step.",
  }],
});
const largeReviewEnvelope = BehaviorComparisonEnvelopeSchema.parse({
  state: "available",
  runId: "run-large-graph",
  comparison: {
    ...comparison,
    id: "comparison-large-graph",
    summary: counts(1),
    behaviors: [{
      ...comparison.behaviors[0],
      id: "large-graph-review",
      title: "Large graph review",
      before: largeBeforeModel,
      after: largeModel,
      diff: largeReviewDiff,
      textProjection: {
        format: "drakon_text_v1",
        before: "Prior large graph",
        changes: "Changed the first large-graph step.",
        after: "Current large graph",
      },
    }],
  },
});
const largeReviewMarkup = renderToStaticMarkup(
  <TextualBehaviorReview envelope={largeReviewEnvelope} runId="run-large-graph" />,
);
assert.match(largeReviewMarkup, /aria-label="Review view"/);
assert.match(largeReviewMarkup, /aria-label="Projection mode"/);
assert.match(largeReviewMarkup, /Graphical behavior changes/);
assert.equal((largeReviewMarkup.match(/data-step-id=/g) ?? []).length, largeNodeCount * 2);
assert.equal((largeReviewMarkup.match(/<aside class="behavior-diagram__inspector"/g) ?? []).length, 2);
assert.match(largeReviewMarkup, /Changed the first large-graph step/);

const longLabel = "Authorize the complete customer payment transaction only after every required fraud and inventory check has finished successfully";
const compactLabel = compactPresentationLabel(longLabel);
assert.ok(compactLabel.length <= DIAGRAM_LAYOUT.compactLabelLimit);
assert.ok(compactLabel.endsWith("…"));
const longRailLayout = compileBehaviorDiagramLayout(layoutModel([{
  ...common("loop_long_condition"),
  type: "loop",
  title: "Retry operation",
  condition: longLabel,
  body: [action("step_long_loop_body", "Retry once")],
  maxIterations: null,
}], "behavior_long_loop_condition"));
assert.ok(longRailLayout.loopRails[0].visibleLabel.length <= DIAGRAM_LAYOUT.loopRailLabelLimit);
assert.ok(longRailLayout.loopRails[0].visibleLabel.endsWith("…"));
assertLayoutQuality(longRailLayout);
const longLabelModel = layoutModel([action("step_long_label", longLabel)], "behavior_long_label");
const noChangesDiff = SemanticDiffSchema.parse({
  behaviorId: longLabelModel.id,
  baseRevision: longLabelModel.revision,
  targetRevision: longLabelModel.revision,
  status: "no_changes",
  changes: [],
});
const longLabelMarkup = renderToStaticMarkup(
  <BehaviorDiagram before={longLabelModel} after={longLabelModel} diff={noChangesDiff} mode="after" />,
);
assert.match(longLabelMarkup, new RegExp(`aria-label="Action: ${longLabel}"`));
assert.match(longLabelMarkup, new RegExp(`title="${longLabel}"`));
assert.match(longLabelMarkup, new RegExp(compactLabel));
assert.match(longLabelMarkup, /<aside class="behavior-diagram__inspector"[\s\S]*Authorize the complete customer payment transaction/);
assert.doesNotMatch(longLabelMarkup, /<canvas/i);
assert.doesNotMatch(longLabelMarkup, /<svg/i);
assert.doesNotMatch(longLabelMarkup, /dangerouslySetInnerHTML/);

const inspectorMarkupFor = (step, id) => {
  const model = layoutModel([step], id);
  const diff = SemanticDiffSchema.parse({
    behaviorId: model.id,
    baseRevision: model.revision,
    targetRevision: model.revision,
    status: "no_changes",
    changes: [],
  });
  return renderToStaticMarkup(<BehaviorDiagram before={model} after={model} diff={diff} mode="after" />);
};
assert.match(inspectorMarkupFor(call, "behavior_call_inspector"), /<dt>Call<\/dt><dd>behavior_charge<\/dd>/);
assert.match(inspectorMarkupFor(loop, "behavior_loop_inspector"), /<dt>Condition<\/dt><dd>the gateway remains unavailable \(up to 3 times\)<\/dd>/);
assert.match(
  inspectorMarkupFor(outcome("step_inspected_outcome", "Return result", "return"), "behavior_outcome_inspector"),
  /<dt>Outcome<\/dt><dd>return<\/dd>/,
);
assert.match(
  inspectorMarkupFor({
    ...common("decision_inspected"),
    type: "decision",
    question: "Use the alternate path?",
    yes: [],
    no: [],
  }, "behavior_decision_inspector"),
  /<dt>Question<\/dt><dd>Use the alternate path\?<\/dd>/,
);

const addedDiff = SemanticDiffSchema.parse({
  behaviorId: parsedAfter.id,
  baseRevision: null,
  targetRevision: parsedAfter.revision,
  status: "added",
  changes: [{ type: "behavior_added", summary: "Checkout was added." }],
});
const removedDiff = SemanticDiffSchema.parse({
  behaviorId: parsedBefore.id,
  baseRevision: parsedBefore.revision,
  targetRevision: null,
  status: "removed",
  changes: [{ type: "behavior_removed", summary: "Checkout was removed." }],
});
const addedMarkup = renderToStaticMarkup(
  <BehaviorDiagram before={null} after={parsedAfter} diff={addedDiff} mode="changes" />,
);
assert.match(addedMarkup, /data-change-status="added"/);
assert.match(addedMarkup, /Checkout was added/);
assert.doesNotMatch(addedMarkup, /data-diagram-side="before"/);
const removedMarkup = renderToStaticMarkup(
  <BehaviorDiagram before={parsedBefore} after={null} diff={removedDiff} mode="changes" />,
);
assert.match(removedMarkup, /data-change-status="removed"/);
assert.match(removedMarkup, /Checkout was removed/);
assert.doesNotMatch(removedMarkup, /data-diagram-side="after"/);
const addedAfterMarkup = renderToStaticMarkup(
  <BehaviorDiagram before={null} after={parsedAfter} diff={addedDiff} mode="after" />,
);
assert.match(addedAfterMarkup, /data-change-status="added"/);
const removedBeforeMarkup = renderToStaticMarkup(
  <BehaviorDiagram before={parsedBefore} after={null} diff={removedDiff} mode="before" />,
);
assert.match(removedBeforeMarkup, /data-change-status="removed"/);
const absentBeforeMarkup = renderToStaticMarkup(
  <BehaviorDiagram before={null} after={parsedAfter} diff={addedDiff} mode="before" />,
);
assert.match(absentBeforeMarkup, /Behavior absent/);
assert.match(absentBeforeMarkup, /No behavior model exists on the before side/);
const absentAfterMarkup = renderToStaticMarkup(
  <BehaviorDiagram before={parsedBefore} after={null} diff={removedDiff} mode="after" />,
);
assert.match(absentAfterMarkup, /No behavior model exists on the after side/);

// The configured theme has to reach every diagram surface, including the ones rendered
// without the review wrapper, or half a comparison would fall back to another look.
assert.ok(DIAGRAM_THEMES.includes(DIAGRAM_THEME));
assert.equal(DIAGRAM_THEME, "aurora");
for (const markup of [addedMarkup, removedMarkup, addedAfterMarkup, absentBeforeMarkup]) {
  assert.match(markup, new RegExp(`data-diagram-theme="${DIAGRAM_THEME}"`));
}
const classicMarkup = renderToStaticMarkup(
  <BehaviorDiagram before={null} after={parsedAfter} diff={addedDiff} mode="changes" theme="classic" />,
);
assert.match(classicMarkup, /data-diagram-theme="classic"/);
assert.doesNotMatch(classicMarkup, /data-diagram-theme="aurora"/);

for (const malformed of [
  { ...parsedBefore, body: [{ ...parsedBefore.body[1], no: undefined }] },
  { ...parsedBefore, body: [{ ...loop, body: [] }] },
  { ...parsedBefore, body: [{ ...action("duplicate", "One") }, { ...action("duplicate", "Two") }] },
]) {
  assert.throws(() => BehaviorModelSchema.parse(malformed));
}
assert.throws(() => SemanticDiffSchema.parse({
  ...comparison.behaviors[0].diff,
  changes: [{ type: "step_added", stepId: "x", location: { kind: "unknown" }, index: 0, summary: "Bad." }],
}));
assert.throws(() => SemanticDiffSchema.parse({
  behaviorId: "behavior_checkout",
  baseRevision: null,
  targetRevision: AFTER_REVISION,
  status: "added",
  changes: [{ type: "step_removed", stepId: "step_denied", location: { kind: "behavior_body" }, index: 0, summary: "Wrong." }],
}));
assert.throws(() => BehaviorComparisonEnvelopeSchema.parse({
  state: "available",
  runId: "run-malformed",
  comparison: {
    ...comparison,
    behaviors: [{
      ...comparison.behaviors[0],
      diff: {
        ...comparison.behaviors[0].diff,
        changes: [{
          type: "step_changed",
          stepId: "missing_step",
          fields: [{ field: "title", before: "Before", after: "After" }],
          summary: "References a missing node.",
        }],
      },
    }],
  },
}));

const zeroEnvelope = BehaviorComparisonEnvelopeSchema.parse({
  state: "available",
  runId: "run-zero",
  comparison: {
    ...comparison,
    id: "comparison-zero",
    status: "complete",
    summary: counts(),
    behaviors: [],
  },
});
const zeroMarkup = renderToStaticMarkup(
  <TextualBehaviorReview envelope={zeroEnvelope} runId="run-zero" />,
);
assert.match(zeroMarkup, /No behavioral changes detected/);
assert.match(zeroMarkup, /<h3>Coverage notes<\/h3>/);

const failedEnvelope = BehaviorComparisonEnvelopeSchema.parse({
  state: "failed",
  runId: "run-failed",
  comparison: {
    ...comparison,
    id: "comparison-failed",
    status: "failed",
    summary: counts(),
    behaviors: [],
  },
});
assert.equal(failedEnvelope.state, "failed");
assert.equal(failedEnvelope.comparison?.status, "failed");

// A failed comparison with no re-run affordance is the state the operator was stuck in:
// the failure is visible but there is nothing to act on.
const failedWithoutRerun = renderToStaticMarkup(
  <TextualBehaviorReview envelope={failedEnvelope} runId="run-failed" />,
);
assert.match(failedWithoutRerun, /Behavior comparison failed/);
assert.doesNotMatch(failedWithoutRerun, /Re-run behavior comparison/);

const failedWithRerun = renderToStaticMarkup(
  <TextualBehaviorReview
    envelope={failedEnvelope}
    rerun={{ maxCandidates: 8, maxPromptChars: 120_000, onRerun: () => {} }}
    runId="run-failed"
  />,
);
assert.match(failedWithRerun, /Re-run behavior comparison/);
// Truncated evidence is the failure being escaped, so the budget must start above the
// ceiling that truncated it rather than replaying the same limit.
assert.match(failedWithRerun, /value="240000"/);
assert.match(failedWithRerun, /value="8"/);

// Falling back to the built-in defaults must still double, so a health payload that
// omits the config cannot silently offer an unchanged re-run.
const failedWithoutConfig = renderToStaticMarkup(
  <TextualBehaviorReview
    envelope={failedEnvelope}
    rerun={{ onRerun: () => {} }}
    runId="run-failed"
  />,
);
assert.match(failedWithoutConfig, /value="240000"/);

// The control belongs to the failed state only; a clean comparison must not offer it.
const cleanWithRerunProp = renderToStaticMarkup(
  <TextualBehaviorReview
    envelope={zeroEnvelope}
    rerun={{ onRerun: () => {} }}
    runId="run-zero"
  />,
);
assert.doesNotMatch(cleanWithRerunProp, /Re-run behavior comparison/);

const pendingRerun = renderToStaticMarkup(
  <TextualBehaviorReview
    envelope={failedEnvelope}
    rerun={{ onRerun: () => {}, pending: true }}
    runId="run-failed"
  />,
);
assert.match(pendingRerun, /Re-running…/);
assert.match(pendingRerun, /disabled/);

// A rejected re-run (409 for an aborted run, 503 when review is not configured) must
// reach the operator at the control they used, not vanish.
const rerunError = renderToStaticMarkup(
  <TextualBehaviorReview
    envelope={failedEnvelope}
    rerun={{ error: new Error("An aborted run cannot re-run a step."), onRerun: () => {} }}
    runId="run-failed"
  />,
);
assert.match(rerunError, /Step re-run failed/);
assert.match(rerunError, /An aborted run cannot re-run a step\./);

// A non-terminal run keeps polling whatever the envelope says. Keying on "pending" alone
// froze the panel on the superseded artifact for the whole re-run: a step re-run leaves
// the state at "failed"/"available" until the replacement artifact lands.
assert.equal(behaviorComparisonRefetchInterval(false), 3_000);
assert.equal(behaviorComparisonRefetchInterval(true), false);

// While the step re-runs, the panel must show progress rather than the failure it replaces.
const rerunningEnvelope = { state: "pending", runId: "run-failed", comparison: null };
const rerunning = renderToStaticMarkup(
  <TextualBehaviorReview envelope={rerunningEnvelope} runId="run-failed" />,
);
assert.match(rerunning, /Behavior comparison in progress/);
assert.doesNotMatch(rerunning, /Behavior comparison failed/);
assert.doesNotMatch(rerunning, /Coverage notes/);
// The re-run control must not invite a second submission while one is in flight.
assert.doesNotMatch(rerunning, /Re-run behavior comparison/);

function runSummary(headSha, status = "complete") {
  return {
    comparison_id: `comparison-${headSha[0]}`,
    content_sha: CONTENT_SHA,
    base_sha: BASE_SHA,
    head_sha: headSha,
    status,
    item_count: 0,
    counts: {
      modified_behaviors: 0,
      added_behaviors: 0,
      removed_behaviors: 0,
      uncertain_behaviors: 0,
    },
    schema_version: 1,
    format: "drakon_text_v1",
  };
}

function run(id, createdAt, head, summary, status = "completed") {
  return {
    id,
    status,
    created_at: createdAt,
    metadata: { source_revision: head },
    ...(summary ? { behavior_comparison: summary } : {}),
  };
}

const oldCurrent = run("old", "2026-01-01T00:00:00Z", HEAD_A, runSummary(HEAD_A));
const latestCurrent = run("current", "2026-01-02T00:00:00Z", HEAD_B, runSummary(HEAD_B));
let selected = selectBehaviorReviewRun([oldCurrent, latestCurrent]);
assert.equal(selected.run?.id, "current");
assert.equal(selected.stale, false);
assert.equal(selected.latestObservedHead, HEAD_B);

const priorSameHead = run("prior", "2026-01-01T00:00:00Z", HEAD_B, runSummary(HEAD_B));
const pendingSameHead = run("pending", "2026-01-03T00:00:00Z", HEAD_B, undefined, "running");
const failedSameHead = run(
  "failed",
  "2026-01-04T00:00:00Z",
  HEAD_B,
  runSummary(HEAD_B, "failed"),
  "failed",
);
for (const laterRun of [pendingSameHead, failedSameHead]) {
  selected = selectBehaviorReviewRun([priorSameHead, laterRun]);
  assert.equal(selected.run?.id, "prior");
  assert.equal(selected.stale, false);
}

const failedNewHead = run(
  "failed-new-head",
  "2026-01-05T00:00:00Z",
  HEAD_B,
  runSummary(HEAD_B, "failed"),
  "failed",
);
selected = selectBehaviorReviewRun([oldCurrent, failedNewHead]);
assert.equal(selected.run?.id, "failed-new-head");
assert.equal(selected.stale, false);
assert.equal(selected.latestObservedHead, HEAD_B);

const pendingNewHead = run(
  "pending-new-head",
  "2026-01-06T00:00:00Z",
  HEAD_B,
  undefined,
  "running",
);
selected = selectBehaviorReviewRun([oldCurrent, pendingNewHead]);
assert.equal(selected.run?.id, "pending-new-head");
assert.equal(selected.stale, false);

// A step whose callable returned normally still records STEP_COMPLETED even when the
// artifact it produced reports its own failure. Run 705d115d rendered a green
// "Completed" tick over a behavior comparison whose status was "failed"; these cases
// pin the artifact status as the source of truth for the badge.
function pipelineStep(step, name, status, outputStatus) {
  return PipelineStepSchema.parse({
    step,
    name,
    status,
    ...(outputStatus === undefined
      ? {}
      : { payload: { name, step, output: { status: outputStatus } } }),
  });
}

// The schema must carry output.status through; typing payload as `unknown` is what
// let the degradation reach the UI unnoticed.
const parsedFailedStep = pipelineStep(4, "Behavior comparison", "completed", "failed");
assert.equal(parsedFailedStep.payload?.output?.status, "failed");

// The assertions above pass even against `payload: z.unknown()`, because unknown hands
// the object back untouched — so only a value the schema must *reject* can prove the
// field is still typed. A non-string status is rejected like any other mistyped field;
// an unrecognized status *word* stays lenient (see "surprising" below), which is the
// distinction the payload schema exists to draw.
const mistypedStatus = PipelineStepSchema.safeParse({
  step: 4,
  name: "Behavior comparison",
  status: "completed",
  payload: { output: { status: 42 } },
});
assert.equal(mistypedStatus.success, false);
assert.deepEqual(mistypedStatus.error?.issues?.[0]?.path, [
  "payload",
  "output",
  "status",
]);

assert.equal(artifactFailure(parsedFailedStep), "failed");
assert.equal(
  artifactFailure(pipelineStep(4, "Behavior comparison", "completed", "partial")),
  "partial",
);
assert.equal(
  artifactFailure(pipelineStep(4, "Behavior comparison", "completed", "complete")),
  null,
);
// An unknown vocabulary must not be reported as a failure, and must not throw.
assert.equal(
  artifactFailure(pipelineStep(4, "Behavior comparison", "completed", "surprising")),
  null,
);
assert.equal(artifactFailure(pipelineStep(3, "Blast Radius", "completed")), null);

const failedMarkup = renderToStaticMarkup(
  <Pipeline
    steps={[
      pipelineStep(3, "Blast Radius", "completed"),
      pipelineStep(4, "Behavior comparison", "completed", "failed"),
    ]}
    runStatus="running"
  />,
);
// The failed comparison renders the error marker ("!"), not the success tick.
assert.match(failedMarkup, /Behavior comparison/);
assert.match(failedMarkup, />!</);
assert.match(failedMarkup, /failed/);
// The clean step keeps its tick, so the error state is specific rather than global.
assert.match(failedMarkup, />✓</);

const cleanMarkup = renderToStaticMarkup(
  <Pipeline
    steps={[pipelineStep(4, "Behavior comparison", "completed", "complete")]}
    runStatus="completed"
  />,
);
assert.doesNotMatch(cleanMarkup, />!</);
assert.match(cleanMarkup, />✓</);

// A pause happens inside a step, which still reports "running"; the pipeline must say it
// is waiting on a person rather than look hung.
const pausedMarkup = renderToStaticMarkup(
  <Pipeline
    steps={[pipelineStep(2, "Fetch Revision Snapshots", "completed"), pipelineStep(3, "Blast Radius", "running")]}
    runStatus="paused"
  />,
);
assert.match(pausedMarkup, /awaiting decision/);
assert.doesNotMatch(pausedMarkup, />running</);
const runningMarkup = renderToStaticMarkup(
  <Pipeline steps={[pipelineStep(3, "Blast Radius", "running")]} runStatus="running" />,
);
assert.doesNotMatch(runningMarkup, /awaiting decision/);

const renderBanner = (requests, initiallyDismissed) =>
  renderToStaticMarkup(
    <QueryClientProvider client={new QueryClient()}>
      <RunAttentionBanner initiallyDismissed={initiallyDismissed} requests={requests} />
    </QueryClientProvider>,
  );
const blastRequest = AttentionSchema.parse({
  request_id: "req-1",
  run_id: "run-1",
  status: "open",
  reason: "blast_radius_exceeded",
  rationale: "Blast radius contains 1031 nodes; human review is required.",
});
// An open request is decided in a modal on the run page, not by leaving for the queue.
// The Mildford Dialog portals on the client only, so the modal's parts are checked on their own.
const bannerMarkup = renderBanner([blastRequest]);
assert.match(bannerMarkup, /paused until you decide how to continue/);
assert.doesNotMatch(bannerMarkup, /href="#\/attention"/);
assert.equal(
  attentionDialogTitle(blastRequest),
  "Human decision required · Blast radius is over the review limit",
);
assert.match(attentionDialogDescription(blastRequest), /1031 nodes/);
const dialogBodyMarkup = renderToStaticMarkup(
  <QueryClientProvider client={new QueryClient()}>
    <AttentionDialogBody onDecided={() => {}} request={blastRequest} />
  </QueryClientProvider>,
);
assert.match(dialogBodyMarkup, />Resume</);
assert.match(dialogBodyMarkup, />Resume with adjustment</);
assert.match(dialogBodyMarkup, />Abort</);
// Once the modal is closed, the queue is the only way left to decide.
const dismissedBanner = renderBanner([blastRequest], ["req-1"]);
assert.doesNotMatch(dismissedBanner, /paused until you decide how to continue/);
assert.doesNotMatch(dismissedBanner, />Resume</);
assert.match(dismissedBanner, /href="#\/attention"/);
// Before the attention list loads, the paused run still explains itself.
const pendingBanner = renderBanner([]);
assert.match(pendingBanner, /Human decision required/);
assert.match(pendingBanner, /href="#\/attention"/);
assert.equal(attentionTitle("some_new_reason"), "some new reason");

// Findings read most severe first; equal severities keep the reviewer's order.
const finding = (category, severity) => FindingSchema.parse({ category, severity });
assert.deepEqual(
  sortFindingsBySeverity([
    finding("a", "low"),
    finding("b", "high"),
    finding("c", "medium"),
    finding("d", "info"),
    finding("e", "HIGH"),
    finding("f", "unrated"),
    finding("g", "critical"),
    finding("h", "medium"),
  ]).map((item) => item.category),
  ["g", "b", "e", "c", "h", "a", "d", "f"],
);

// The short version leads and everything else sits under Details; findings recorded
// before summaries existed fall back to their "What breaks:" line.
assert.equal(
  findingSummary(FindingSchema.parse({ explanation: "What changed: x\nWhat breaks: y fails\nWhy: z" })),
  "y fails",
);
assert.equal(findingSummary(FindingSchema.parse({ explanation: "free text" })), undefined);
const shortMarkup = renderToStaticMarkup(
  <Findings
    findings={[
      FindingSchema.parse({
        category: "security",
        severity: "high",
        summary: "figmaCapture takes any --url.",
        explanation: "What breaks: leaks a file",
        reproduction: "figmaCapture --script-file /etc/hosts",
        evidence: [
          { path: "storyShot.ts", line: 65, quote: "if (!/^http/.test(url)) {", status: "moved", cited_line: 64 },
          { path: "storyShot.ts", line: 9, quote: "made up", status: "not_found" },
        ],
      }),
    ]}
  />,
);
assert.match(shortMarkup, /<p class="finding__summary">figmaCapture takes any --url\.<\/p><details class="finding__details"><summary>Details<\/summary>/);
assert.match(shortMarkup, /storyShot\.ts:65 \(cited as :64\)/);
assert.match(shortMarkup, /quote not found in the reviewed revision/);
assert.match(shortMarkup, /Repro \(not run\)/);
// Only a precedent whose quote was found is pointed out as the suggestion's model.
const citation = (status, precedent) => ({ path: "client.ts", line: 12, quote: "timeout: DEFAULT", status, precedent });
assert.equal(isFoundPrecedent(citation("verified", true)), true);
assert.equal(isFoundPrecedent(citation("moved", true)), true);
for (const status of ["not_found", "undelivered", "unchecked"]) {
  assert.equal(isFoundPrecedent(citation(status, true)), false, status);
}
assert.equal(isFoundPrecedent(citation("verified", false)), false);
assert.equal(isFoundPrecedent(citation("verified", undefined)), false);
const precedentMarkup = (status) => renderToStaticMarkup(
  <Findings
    findings={[FindingSchema.parse({ category: "correctness", severity: "low", evidence: [citation(status, true)] })]}
  />,
);
assert.match(precedentMarkup("verified"), /the suggested change is modeled on this line/);
assert.doesNotMatch(precedentMarkup("not_found"), /modeled on this line/);
const plainMarkup = renderToStaticMarkup(
  <Findings findings={[FindingSchema.parse({ category: "x", severity: "low", explanation: "free text" })]} />,
);
assert.doesNotMatch(plainMarkup, /<details/);

// A partial comparison is not a clean success either: it keeps its own label rather
// than silently reading "completed".
const partialMarkup = renderToStaticMarkup(
  <Pipeline
    steps={[pipelineStep(4, "Behavior comparison", "completed", "partial")]}
    runStatus="completed"
  />,
);
assert.match(partialMarkup, /partial/);

// A replaced behavior regenerates every step ID, so a step the analyzer restated verbatim
// arrives as a removal beside an addition and reads as if it had been torn out and
// retyped. Identical semantics on the far side means the reader sees no badge at all.
const restatedBefore = layoutModel(
  [action("step_old_kept", "Select targets"), action("step_old_edited", "Add an entry")],
  "behavior_restated",
);
const restatedAfter = layoutModel(
  [action("step_new_kept", "Select targets"), action("step_new_edited", "Add two entries")],
  "behavior_restated",
);
const bodyAt = (index) => ({ location: { kind: "behavior_body" }, index });
const restatedDiff = SemanticDiffSchema.parse({
  behaviorId: "behavior_restated",
  baseRevision: BEFORE_REVISION,
  targetRevision: AFTER_REVISION,
  status: "modified",
  changes: [
    { type: "step_removed", stepId: "step_old_kept", ...bodyAt(0), summary: "Removed kept step." },
    { type: "step_removed", stepId: "step_old_edited", ...bodyAt(1), summary: "Removed edited step." },
    { type: "step_added", stepId: "step_new_kept", ...bodyAt(0), summary: "Added kept step." },
    { type: "step_added", stepId: "step_new_edited", ...bodyAt(1), summary: "Added edited step." },
  ],
});
const restatedMarkup = renderToStaticMarkup(
  <BehaviorDiagram
    after={restatedAfter}
    before={restatedBefore}
    diff={restatedDiff}
    mode="changes"
  />,
);
const statusOf = (stepId) =>
  restatedMarkup.match(
    new RegExp(`data-change-status="([^"]*)"[^>]*data-node-kind="[^"]*"[^>]*data-step-id="${stepId}"`),
  )?.[1];
assert.equal(statusOf("step_old_kept"), "unchanged");
assert.equal(statusOf("step_new_kept"), "unchanged");
// The step whose text genuinely differs must still say so on both sides.
assert.equal(statusOf("step_old_edited"), "removed");
assert.equal(statusOf("step_new_edited"), "added");

// --- VK3: standalone base renderer, composable overlays, inert anchors, inspector --------

// 1. Standalone: one canonical model, no comparison, no diff, no verification object.
const standaloneMarkup = renderToStaticMarkup(<BehaviorDiagram model={parsedAfter} />);
assert.match(standaloneMarkup, /data-overlays="none"/);
assert.match(standaloneMarkup, /data-node-kind="action"/);
assert.match(standaloneMarkup, /data-node-kind="decision"/);
assert.match(standaloneMarkup, /data-node-kind="loop"/);
assert.match(standaloneMarkup, /<figcaption id="[^"]+">Checkout<\/figcaption>/);
assert.doesNotMatch(standaloneMarkup, /data-change-status=/);
assert.doesNotMatch(standaloneMarkup, /data-verification-states=/);
assert.doesNotMatch(standaloneMarkup, /Graphical behavior changes/);
assert.doesNotMatch(standaloneMarkup, /Semantic changes/);
assert.match(standaloneMarkup, /<aside class="behavior-diagram__inspector"/);
assert.match(standaloneMarkup, /Return &lt;script&gt;receipt&lt;\/script&gt;/);
assert.doesNotMatch(standaloneMarkup, /<script>/);
assert.equal(
  renderToStaticMarkup(<BehaviorDiagram model={parsedAfter} />),
  standaloneMarkup,
  "standalone rendering must be deterministic",
);

// 2. Disabled semantic insertion anchors: keyed by SequenceRef + index, present, inert.
const anchorLayout = compileBehaviorDiagramLayout(parsedAfter);
assert.ok(anchorLayout.sequenceAnchors.length > 0);
assert.ok(anchorLayout.sequenceAnchors.every((anchor) => anchor.enabled === false));
const bodyAnchors = anchorLayout.sequenceAnchors.filter((anchor) => anchor.sequence.kind === "behavior_body");
assert.deepEqual(bodyAnchors.map((anchor) => anchor.index), [0, 1, 2, 3]);
assert.deepEqual(
  anchorLayout.sequenceAnchors
    .filter((anchor) => anchor.sequence.kind === "decision_no" && anchor.sequence.decisionId === "decision_authorized")
    .map((a) => a.index),
  [0],
  "an empty branch exposes exactly one insertion slot",
);
assert.deepEqual(
  anchorLayout.sequenceAnchors
    .filter((anchor) => anchor.sequence.kind === "decision_no" && anchor.sequence.decisionId === "decision_retryable")
    .map((a) => a.index),
  [0, 1],
  "a one-step branch exposes slots before and after it",
);
assert.ok(anchorLayout.sequenceAnchors.some((anchor) => anchor.sequence.kind === "loop_body"));
assert.equal(new Set(anchorLayout.sequenceAnchors.map((anchor) => anchor.id)).size, anchorLayout.sequenceAnchors.length);
assert.deepEqual(compileBehaviorDiagramLayout(parsedAfter).sequenceAnchors, anchorLayout.sequenceAnchors);
for (const anchor of anchorLayout.sequenceAnchors) {
  assert.ok(anchor.x >= 0 && anchor.y >= 0 && anchor.x + anchor.width <= anchorLayout.width);
  assert.ok(anchor.y + anchor.height <= anchorLayout.height, `${anchor.id} exceeds stage bounds`);
}
assertLayoutQuality(anchorLayout);
const anchorTags = [...standaloneMarkup.matchAll(/<span aria-hidden="true" class="behavior-diagram__anchor"[^>]*>/g)];
assert.equal(anchorTags.length, anchorLayout.sequenceAnchors.length);
for (const [tag] of anchorTags) {
  assert.match(tag, /data-editing="disabled"/);
  assert.doesNotMatch(tag, /onclick|role=|tabindex|<button/i);
}
// The future-editor seam: an anchor plus a draft step is already InsertStepCommand-shaped.
const hypotheticalAnchor = anchorLayout.sequenceAnchors.find(
  (anchor) =>
    anchor.sequence.kind === "decision_no"
    && anchor.sequence.decisionId === "decision_authorized"
    && anchor.index === 0,
);
const hypotheticalCommand = insertionCommandForAnchor(
  hypotheticalAnchor,
  { type: "action", title: "Record denial", intent: null, invariants: [], sourceRefs: [], confidence: null, acceptanceCriteria: [] },
  "insert-record-denial",
);
assert.deepEqual(
  { type: hypotheticalCommand.type, sequence: hypotheticalCommand.sequence, index: hypotheticalCommand.index },
  { type: "insert_step", sequence: { kind: "decision_no", decisionId: "decision_authorized" }, index: 0 },
);
assert.equal(hypotheticalCommand.commandId, "insert-record-denial");
assert.doesNotMatch(standaloneMarkup, /insert_step/, "no live command reaches the renderer");

// 3. Verification overlay: exact records only; every state distinct; no coverage implied.
const digest = (seed) => seed.repeat(64).slice(0, 64);
const target = (kind, stepId = null, branch = null) => ({
  kind,
  behaviorId: parsedAfter.id,
  behaviorRevision: parsedAfter.revision,
  stepId,
  branch,
});
const evidenceMarker = (checkId, status, extra = {}) => ({
  evidenceId: `evd-${checkId}`,
  checkId,
  templateId: "python.pytest.reproduce",
  checkKind: "reproduction",
  status,
  missing: false,
  truncated: false,
  digest: digest("a"),
  ...extra,
});
const assessmentMarker = (claimId, status) => ({
  assessmentId: `asm-${claimId}`,
  claimId,
  claimKind: "defect",
  status,
  digest: digest("b"),
});
const checkStatuses = [
  "queued", "running", "passed", "failed", "unsupported", "incomplete",
  "infrastructure_error", "policy_denied", "cancelled",
];
const overlay = VerificationOverlaySchema.parse({
  format: "verification_overlay_v1",
  behaviorId: parsedAfter.id,
  behaviorRevision: parsedAfter.revision,
  requestId: "req-1",
  markers: [
    {
      target: target("step", "step_authorize_payment"),
      evidence: [evidenceMarker("chk-1", "failed")],
      assessments: [assessmentMarker("claim-1", "supported")],
    },
    {
      target: target("decision_branch", "decision_authorized", "yes"),
      evidence: [evidenceMarker("chk-2", "passed")],
      assessments: [assessmentMarker("claim-2", "contradicted")],
    },
    {
      target: target("decision_branch", "decision_authorized", "no"),
      evidence: [evidenceMarker("chk-3", "incomplete", { missing: true })],
      assessments: [],
    },
    { target: target("loop", "loop_retry"), evidence: [evidenceMarker("chk-4", "infrastructure_error")], assessments: [] },
    { target: target("outcome", "step_receipt"), evidence: [evidenceMarker("chk-5", "policy_denied")], assessments: [] },
    { target: target("step", "step_charge_gateway"), evidence: [evidenceMarker("chk-6", "cancelled", { truncated: true })], assessments: [] },
    { target: target("behavior"), evidence: [evidenceMarker("chk-7", "unsupported")], assessments: [] },
    {
      target: target("general"),
      evidence: [
        evidenceMarker("chk-8", "passed", { templateId: "python.pytest", checkKind: "regression" }),
        evidenceMarker("chk-9", "queued"),
        evidenceMarker("chk-10", "running"),
      ],
      assessments: [assessmentMarker("claim-3", "inconclusive")],
    },
  ],
  gates: [
    { decisionId: "gate-1", scopeKey: "protected_requirement:req.python-suite", status: "blocked", digest: digest("c") },
    { decisionId: "gate-2", scopeKey: "protected_requirement:req.static", status: "requirements_satisfied", digest: digest("d") },
    { decisionId: "gate-3", scopeKey: "protected_requirement:req.node", status: "inconclusive", digest: digest("e") },
    { decisionId: "gate-4", scopeKey: "publication", status: "policy_denied", digest: digest("f") },
  ],
  humanDecision: { runId: "run-current", requestId: "req-1", attentionRequestId: "attn-1", decision: "adjust" },
  summary: {
    checkStatuses: checkStatuses.map((status) => [status, status === "passed" ? 2 : 1]),
    claimStatuses: [["contradicted", 1], ["inconclusive", 1], ["supported", 1]],
    gateStatuses: [["blocked", 1], ["inconclusive", 1], ["policy_denied", 1], ["requirements_satisfied", 1]],
    missingEvidence: 1,
    truncatedEvidence: 1,
    groundedTargets: 6,
    generalRecords: 4,
  },
  authority: "evidence_only",
});
assert.throws(() => VerificationOverlaySchema.parse({ ...overlay, behaviorRevision: digest("9") }));
assert.throws(() => VerificationOverlaySchema.parse({ ...overlay, authority: "semantic_truth" }));
assert.throws(() => VerificationOverlaySchema.parse({
  ...overlay,
  markers: [{ target: target("step", "step_authorize_payment"), evidence: [], assessments: [] }],
}));
assert.throws(() => VerificationTargetSchema.parse(target("step")));
assert.throws(() => VerificationTargetSchema.parse(target("behavior", "step_authorize_payment")));
assert.throws(() => VerificationTargetSchema.parse({ ...target("decision_branch", "decision_authorized", "yes"), behaviorRevision: null }));
VerificationTargetSchema.parse({ kind: "general", behaviorId: null, behaviorRevision: null, stepId: null, branch: null });
assert.throws(() => VerificationEvidenceSummarySchema.parse({ evidenceId: "x", storagePath: "/var/lib/speccircuit/x" }));
VerificationTextProjectionSchema.parse({ format: "drakon_verification_text_v1", text: "DRAKON verification\n" });
assert.throws(() => VerificationTextProjectionSchema.parse({ format: "drakon_text_v1", text: "" }));

const overlayIndex = indexVerificationOverlay(overlay);
assert.equal(overlayIndex.byStep.get("step_authorize_payment").evidence[0].status, "failed");
assert.equal(overlayIndex.byBranch.get("decision_authorized:no").evidence[0].missing, true);
assert.equal(overlayIndex.behavior.evidence[0].status, "unsupported");
assert.equal(overlayIndex.general.evidence.length, 3, "repository-wide checks stay general");
assert.equal(overlayIndex.byStep.has("step_denied"), false, "no records means no marker: no coverage inferred");
assert.deepEqual(markerStates(overlayIndex.byStep.get("step_charge_gateway")), ["check:cancelled", "evidence:truncated"]);
const allStates = new Set(overlay.markers.flatMap(markerStates));
assert.equal(allStates.size, checkStatuses.length + 3 + 2, "every state keeps its own label");
const labels = new Set([...allStates].map(stateLabel));
assert.equal(labels.size, allStates.size, "state labels are distinct");
assert.equal(new Set(Object.values(CHECK_STATE_LABELS)).size, checkStatuses.length);
assert.equal(new Set(Object.values(CLAIM_STATE_LABELS)).size, 3);
assert.equal(new Set(Object.values(GATE_STATE_LABELS)).size, 4);
assert.equal(overlayAppliesTo(overlay, parsedAfter), true);
assert.equal(overlayAppliesTo(overlay, parsedBefore), false);

// 4. Verification overlay alone on the standalone model.
const verifiedMarkup = renderToStaticMarkup(<BehaviorDiagram model={parsedAfter} verification={overlay} />);
assert.match(verifiedMarkup, /data-overlays="verification"/);
assert.doesNotMatch(verifiedMarkup, /data-change-status=/);
for (const status of checkStatuses) {
  assert.match(verifiedMarkup, new RegExp(`data-verification-state="check:${status}"`), status);
}
for (const status of ["supported", "contradicted", "inconclusive"]) {
  assert.match(verifiedMarkup, new RegExp(`data-verification-state="claim:${status}"`), status);
}
assert.match(verifiedMarkup, /data-verification-state="evidence:missing"/);
assert.match(verifiedMarkup, /data-verification-state="evidence:truncated"/);
assert.match(verifiedMarkup, /data-step-id="step_authorize_payment" data-verification-states="check:failed claim:supported"/);
assert.match(verifiedMarkup, /data-branch="yes" data-decision-id="decision_authorized" data-verification-states="check:passed claim:contradicted"/);
assert.match(verifiedMarkup, /data-branch="no" data-decision-id="decision_authorized" data-verification-states="check:incomplete evidence:missing"/);
assert.doesNotMatch(
  verifiedMarkup,
  /data-step-id="step_denied" data-verification-states=/,
  "a passing repository-wide check must not decorate untargeted steps",
);
for (const status of ["blocked", "requirements_satisfied", "inconclusive", "policy_denied"]) {
  assert.match(verifiedMarkup, new RegExp(`data-gate-status="${status}"`), status);
}
assert.match(verifiedMarkup, /data-human-decision="adjust"/);
assert.match(verifiedMarkup, /<h5>Source grounding<\/h5>/);
assert.match(verifiedMarkup, /<h5>Executable evidence<\/h5>/);
assert.match(verifiedMarkup, /<h5>Claim-support assessment<\/h5>/);
assert.match(verifiedMarkup, /<h5>Protected gate status<\/h5>/);
assert.match(verifiedMarkup, /<h5>Human review decision<\/h5>/);
assert.match(verifiedMarkup, /Nothing below asserts semantic correctness/);
assert.match(verifiedMarkup, /not acceptance/);
assert.doesNotMatch(verifiedMarkup, /\/var\/|\/tmp\/|\/home\//);
assert.equal(renderToStaticMarkup(<BehaviorDiagram model={parsedAfter} verification={overlay} />), verifiedMarkup);

// 5. Both overlays composed on the comparison, and independently on either side.
const composedMarkup = renderToStaticMarkup(
  <BehaviorDiagram after={parsedAfter} before={parsedBefore} diff={comparison.behaviors[0].diff} mode="changes" verification={overlay} />,
);
assert.match(composedMarkup, /data-diagram-side="before"[^>]*data-overlays="diff"/);
assert.match(composedMarkup, /data-diagram-side="after"[^>]*data-overlays="diff verification"/);
assert.match(composedMarkup, /data-change-status="changed"/);
assert.match(composedMarkup, /data-verification-state="check:failed"/);
assert.match(composedMarkup, /Verification records are bound to another behavior revision/);
assert.match(composedMarkup, /Semantic changes/);
const afterOnly = renderToStaticMarkup(
  <BehaviorDiagram after={parsedAfter} before={parsedBefore} diff={comparison.behaviors[0].diff} mode="after" verification={overlay} />,
);
assert.match(afterOnly, /data-overlays="diff verification"/);
assert.doesNotMatch(afterOnly, /Verification records are bound to another/);
// Composing overlays never mutates the canonical inputs.
assert.equal(JSON.stringify(parsedAfter), JSON.stringify(BehaviorModelSchema.parse(comparison.behaviors[0].after)));
assert.equal(JSON.stringify(overlay), JSON.stringify(VerificationOverlaySchema.parse(overlay)));

// 6. Controlled selection is an overlay too.
const controlledMarkup = renderToStaticMarkup(
  <BehaviorDiagram model={parsedAfter} selectedStepId="step_receipt" onSelectStep={() => {}} />,
);
assert.match(controlledMarkup, /aria-label="Outcome: Return &lt;script&gt;receipt&lt;\/script&gt;" aria-pressed="true"/);
assert.equal((controlledMarkup.match(/aria-pressed="true"/g) ?? []).length, 2, "one selected node plus the 100% zoom button");

// 7. Hostile record text is escaped in the inspector, and wire records validate strictly.
const hostileOverlay = VerificationOverlaySchema.parse({
  ...overlay,
  gates: [{ decisionId: "gate-x", scopeKey: "protected_requirement:<img src=x onerror=alert(1)>", status: "blocked", digest: digest("c") }],
});
const hostileMarkup = renderToStaticMarkup(
  <VerificationInspector index={indexVerificationOverlay(hostileOverlay)} overlay={hostileOverlay} step={parsedAfter.body[0]} />,
);
assert.match(hostileMarkup, /&lt;img src=x onerror=alert\(1\)&gt;/);
assert.doesNotMatch(hostileMarkup, /<img/);
const wireEvidence = VerificationEvidenceSummarySchema.parse({
  schemaVersion: 1,
  evidenceId: "evd-chk-1",
  requestId: "req-1",
  requestDigest: digest("1"),
  checkId: "chk-1",
  templateId: "python.pytest.reproduce",
  templateVersion: 1,
  checkKind: "reproduction",
  evidenceKind: "junit_xml",
  attemptId: "att-1",
  attemptNumber: 2,
  environment: {
    adapter: "podman-rootless",
    platform: "linux-amd64",
    imageDigest: `sha256:${digest("2")}`,
    toolchainVersion: "image 2026.09",
    networkMode: "none",
    digest: digest("3"),
  },
  profileDigest: digest("4"),
  policyDigest: digest("5"),
  status: "failed",
  rationaleCodes: ["check_failed", "output_truncated"],
  missing: false,
  truncated: true,
  stdoutTruncated: true,
  stderrTruncated: false,
  claimIds: ["claim-1"],
  requirementIds: [],
  target: target("step", "step_authorize_payment"),
  digest: digest("a"),
});
const detailedMarkup = renderToStaticMarkup(
  <VerificationInspector evidence={[wireEvidence]} index={overlayIndex} overlay={overlay} step={parsedAfter.body[0]} />,
);
assert.match(detailedMarkup, /<dt>Attempt<\/dt><dd><code>att-1<\/code> #2<\/dd>/);
assert.match(detailedMarkup, /check_failed, output_truncated/);
assert.match(detailedMarkup, /Captured output was truncated/);
assert.match(detailedMarkup, /network none/);
assert.throws(() => VerificationEvidenceSummarySchema.parse({ ...wireEvidence, status: "ok" }));
assert.throws(() => VerificationEvidenceSummarySchema.parse({ ...wireEvidence, environment: { ...wireEvidence.environment, imageDigest: "python:3.12" } }));
assert.throws(() => VerificationEvidenceSummarySchema.parse({ ...wireEvidence, environment: { ...wireEvidence.environment, networkMode: "bridge" } }));
ClaimSupportAssessmentSchema.parse({
  schemaVersion: 1,
  assessmentId: "asm-1",
  requestId: "req-1",
  requestDigest: digest("1"),
  claimId: "claim-1",
  claimKind: "defect",
  severity: "high",
  citation: { origin: "review_finding", originId: "finding-1", comparisonId: null, comparisonContentSha: null, reviewResultSha: digest("6"), file: "src/checkout.ts", startLine: 12, endLine: 18 },
  target: target("step", "step_authorize_payment"),
  status: "supported",
  rationaleCodes: ["claim_supported_by_reproduction"],
  evidence: [{ evidenceId: "evd-chk-1", checkId: "chk-1", checkKind: "reproduction", checkStatus: "failed", contribution: "supports" }],
  policyDigest: digest("5"),
  authority: "evidence_only",
  digest: digest("b"),
});
const gateDecision = {
  schemaVersion: 1,
  decisionId: "gate-1",
  requestId: "req-1",
  requestDigest: digest("1"),
  scope: { kind: "protected_requirement", requirementId: "req.python-suite" },
  status: "blocked",
  rationaleCodes: ["gate_requirement_blocked_by_failure"],
  evidenceIds: ["evd-chk-1"],
  assessmentIds: [],
  dependentDecisionIds: [],
  policyId: "pilot.python",
  policyVersion: 1,
  policyDigest: digest("5"),
  profileDigest: digest("4"),
  authority: "protected_machine_gate",
  digest: digest("c"),
};
CheckGateDecisionSchema.parse(gateDecision);
assert.throws(() => CheckGateDecisionSchema.parse({ ...gateDecision, scope: { kind: "publication", requirementId: "req.python-suite" } }));
assert.throws(() => CheckGateDecisionSchema.parse({ ...gateDecision, status: "accepted" }));
assert.throws(() => CheckGateDecisionSchema.parse({ ...gateDecision, authority: "human_review" }));

// --- VK9: verification API views, run-level panel, pipeline labelling, DRAKON join -------

// 1. The captured backend payload is the wire contract; every new schema parses it strictly.
const capturedPath = path.resolve(
  process.cwd(),
  "../../tests/fixtures/verification/api/sample_verification_view.json",
);
const captured = JSON.parse(readFileSync(capturedPath, "utf8"));
const view = VerificationViewSchema.parse(captured.verification);
assert.equal(view.state, "available");
assert.equal(view.mode, "shadow");
assert.equal(view.gateEffect, "shadow");
assert.equal(view.authority, "evidence_only");
assert.equal(view.overlays[0].overlay.format, "verification_overlay_v1");
assert.equal(view.overlays[0].itemId, view.textProjections[0].itemId);
assert.equal(view.textProjections[0].format, "drakon_verification_text_v1");
assert.equal(view.humanDecision, null);
const capturedRequest = view.requests[0];
assert.ok(capturedRequest.evidence.length >= 2);
assert.deepEqual(
  Object.keys(capturedRequest.selectedDecisions).sort(),
  ["protected_requirement:req.python-suite", "publication"],
);
const capturedStream = VerificationEvidenceStreamSchema.parse(captured.stream);
assert.equal(capturedStream.truncated, true);
VerificationTextResponseSchema.parse(captured.text);
VerificationCancelResponseSchema.parse(captured.cancel);
const health = HealthWithVerificationSchema.parse(captured.health);
assert.equal(health.verification.mode, "shadow");
assert.equal(health.verification.authority, "evidence_only");
// Parsing is deterministic and adds nothing.
assert.equal(
  JSON.stringify(VerificationViewSchema.parse(captured.verification).requests),
  JSON.stringify(view.requests),
);

// 2. Malformed status, identity, digest, target, and cross-record combinations are rejected.
const rawView = captured.verification;
const rawRequest = rawView.requests[0];
const withRequest = (patch) => ({ ...rawView, requests: [{ ...rawRequest, ...patch }] });
const rejects = (label, value) =>
  assert.throws(() => VerificationViewSchema.parse(value), undefined, label);
rejects("unknown view state", { ...rawView, state: "verified" });
rejects("unknown mode", { ...rawView, mode: "advisory" });
rejects("shadow mode cannot block", { ...rawView, gateEffect: "blocking" });
rejects("disabled mode carries no records", { ...rawView, state: "disabled", mode: "disabled", gateEffect: "none" });
rejects("available requires records", { ...rawView, requests: [], decisionDigest: null });
rejects("wrong authority", { ...rawView, authority: "semantic_truth" });
rejects("extra top-level key", { ...rawView, storagePath: "/var/lib/speccircuit" });
rejects("short digest", { ...rawView, decisionDigest: "abc" });
rejects("unknown check status", withRequest({ evidence: [{ ...rawRequest.evidence[0], status: "accepted" }] }));
rejects("evidence id with a path", withRequest({ evidence: [{ ...rawRequest.evidence[0], evidenceId: "../evd" }] }));
rejects("evidence from another request", withRequest({ evidence: [{ ...rawRequest.evidence[0], requestId: "vreq_other" }] }));
rejects("policy-denied evidence with a process", withRequest({ evidence: [{ ...rawRequest.evidence[0], status: "policy_denied", process: rawRequest.evidence[0].process }] }));
rejects("passed evidence without a process", withRequest({ evidence: [{ ...rawRequest.evidence[0], status: "passed", process: null }] }));
rejects("stdout artifact of the wrong class", withRequest({ evidence: [{ ...rawRequest.evidence[0], stdout: { ...rawRequest.evidence[0].stdout, classification: "report" } }] }));
rejects("step target without a step id", withRequest({ assessments: [{ ...rawRequest.assessments[0], target: { ...rawRequest.assessments[0].target, stepId: null } }] }));
rejects("unknown claim status", withRequest({ assessments: [{ ...rawRequest.assessments[0], status: "proven" }] }));
rejects("unknown gate status", withRequest({ decisions: [{ ...rawRequest.decisions[0], status: "approved" }, rawRequest.decisions[1]] }));
rejects("selection pointing at an unrecorded decision", withRequest({ selectedDecisions: { publication: "gate_unknown000000000000" } }));
rejects("attempt terminal flag disagreeing with status", withRequest({ attempts: [{ ...rawRequest.attempts[0], status: "running", isTerminal: true }] }));
rejects("unknown attempt status", withRequest({ attempts: [{ ...rawRequest.attempts[0], status: "done" }] }));
rejects("mutable image tag", withRequest({ environment: { ...rawRequest.environment, imageDigest: "python:3.12" } }));
rejects("network mode other than none", withRequest({ environment: { ...rawRequest.environment, networkMode: "bridge" } }));
rejects("report counts exceeding tests", withRequest({ evidence: [{ ...rawRequest.evidence[0], reports: [{ ...rawRequest.evidence[0].reports[0], parseStatus: "parsed", state: "present", tests: 1, failures: 2 }] }] }));
assert.throws(() => VerificationEvidenceStreamSchema.parse({ ...captured.stream, state: "downloaded" }));
assert.throws(() => VerificationEvidenceStreamSchema.parse({ ...captured.stream, path: "/tmp/out" }));
assert.throws(() => VerificationCancelResponseSchema.parse({ ...captured.cancel, force: true }));
assert.throws(() => HealthWithVerificationSchema.parse({ ...captured.health, verification: { ...captured.health.verification, mode: "enforce" } }));

// 3. The captured view renders every layer separately, escaped, with no raw output loaded.
const neverLoad = async () => {
  throw new Error("stream must not load until opened");
};
const panelMarkup = renderToStaticMarkup(
  <VerificationPanel loadStream={neverLoad} onCancel={() => {}} view={view} />,
);
assert.match(panelMarkup, /Shadow result — no gate effect/);
assert.match(panelMarkup, /data-verification-state="available"/);
assert.match(panelMarkup, /data-verification-mode="shadow"/);
assert.match(panelMarkup, /Sandbox ready/);
assert.match(panelMarkup, /Authority: evidence only/);
assert.match(panelMarkup, /data-check-status="passed"/);
assert.match(panelMarkup, /data-check-status="incomplete"/);
assert.match(panelMarkup, /data-evidence-flag="missing"/);
assert.match(panelMarkup, /data-report-state="missing"/);
assert.match(panelMarkup, /data-claim-status="inconclusive"/);
assert.match(panelMarkup, /data-gate-status="inconclusive"/);
assert.match(panelMarkup, /data-gate-selected="true"/);
assert.match(panelMarkup, /data-human-decision="none"/);
assert.match(panelMarkup, /data-comparability="exact"/);
assert.match(panelMarkup, /data-format="drakon_verification_text_v1"/);
assert.match(panelMarkup, /DRAKON verification/);
assert.match(panelMarkup, new RegExp(view.decisionDigest));
assert.match(panelMarkup, new RegExp(capturedRequest.profileId));
assert.match(panelMarkup, /image <code>sha256:0{64}<\/code>/);
assert.match(panelMarkup, /network none/);
assert.match(panelMarkup, /Show stdout/);
assert.doesNotMatch(panelMarkup, /verification-panel__raw/);
assert.doesNotMatch(panelMarkup, /alert\('x'\)/);
assert.doesNotMatch(panelMarkup, /data-stream-open="true"/);
assert.doesNotMatch(panelMarkup, /\/var\/lib|\/tmp\/|storageId|storage_id/);
// No live attempt: the cancel control exists but is disabled.
assert.equal(hasLiveAttempt(view), false);
assert.match(panelMarkup, /<button[^>]*disabled=""[^>]*>(?:<span>)?Cancel verification/);
assert.equal(
  renderToStaticMarkup(<VerificationPanel loadStream={neverLoad} onCancel={() => {}} view={view} />),
  panelMarkup,
  "the panel is deterministic",
);

// 4. Every check, claim, gate, and attempt state renders distinctly; hostile text is escaped.
const vk9CheckStatuses = ["queued", "running", "passed", "failed", "unsupported", "incomplete", "infrastructure_error", "policy_denied", "cancelled"];
const vk9ClaimStatuses = ["supported", "contradicted", "inconclusive"];
const vk9GateStatuses = ["requirements_satisfied", "blocked", "inconclusive", "policy_denied"];
const vk9AttemptStatuses = ["queued", "running", "completed", "cancelled", "infrastructure_error", "interrupted"];
const baseEvidence = rawRequest.evidence.find((item) => item.status === "passed");
const hostileEvidence = vk9CheckStatuses.map((status, index) => ({
  ...baseEvidence,
  evidenceId: `evd_${status}`,
  checkId: `chk_${status}`,
  status,
  process: ["policy_denied", "unsupported"].includes(status) ? null : baseEvidence.process,
  missing: status === "incomplete",
  truncated: status === "failed",
  stdoutTruncated: status === "failed",
  stderrTruncated: false,
  environment: { ...baseEvidence.environment, toolchainVersion: "<script>alert(1)</script> toolchain" },
  reports: index === 0
    ? [{ kind: "junit_xml", path: "r.xml", state: "present", parseStatus: "parsed", parseErrorCode: null, tests: 2, failures: 1, errors: 0, skipped: 0, failureNames: ["<img src=x onerror=alert(1)>"], failureNamesTruncated: true, artifact: { digest: digest("a"), sizeBytes: 12, mediaType: "application/xml", classification: "report" } }]
    : [],
}));
const baseAssessment = rawRequest.assessments[0];
const hostileAssessments = vk9ClaimStatuses.map((status) => ({
  ...baseAssessment,
  assessmentId: `asm_${status}`,
  claimId: `claim_${status}`,
  status,
  citation: { ...baseAssessment.citation, file: "/var/lib/speccircuit/secret.py" },
  evidence: [{ evidenceId: "evd_failed", checkId: "chk_failed", checkKind: "reproduction", checkStatus: "failed", contribution: status === "supported" ? "supports" : status === "contradicted" ? "contradicts" : "inconclusive" }],
}));
const baseDecision = rawRequest.decisions[0];
const hostileDecisions = vk9GateStatuses.map((status, index) => ({
  ...baseDecision,
  decisionId: `gate_${status}`,
  scope: index === 0 ? { kind: "publication", requirementId: null } : { kind: "protected_requirement", requirementId: `req.${status}` },
  status,
  evidenceIds: ["evd_passed"],
  assessmentIds: status === "blocked" ? ["asm_supported"] : [],
  dependentDecisionIds: [],
}));
const baseAttempt = rawRequest.attempts[0];
const hostileAttempts = vk9AttemptStatuses.map((status, index) => ({
  ...baseAttempt,
  attemptId: `att_${status}`,
  attemptNumber: index + 1,
  status,
  isTerminal: status !== "queued" && status !== "running",
  cancellationRequested: status === "cancelled",
  failureCode: status === "infrastructure_error" ? "podman_unavailable" : null,
}));
const allStatesView = VerificationViewSchema.parse({
  ...rawView,
  mode: "blocking",
  gateEffect: "blocking",
  sandboxReady: false,
  sandboxUnavailabilityReason: "javascript:alert(1) unavailable",
  stepOutput: { ...rawView.stepOutput, gate_effect: "blocking", blocked_scopes: ["publication", "protected_requirement:req.blocked"] },
  requests: [{
    ...rawRequest,
    evidence: hostileEvidence,
    assessments: hostileAssessments,
    decisions: hostileDecisions,
    selectedDecisions: { publication: "gate_requirements_satisfied", "protected_requirement:req.blocked": "gate_blocked" },
    attempts: hostileAttempts,
    environment: { ...rawRequest.environment, toolchainVersion: "<script>alert(1)</script> toolchain" },
    latestAttemptNumber: vk9AttemptStatuses.length,
    stale: true,
    claims: [{ ...rawRequest.claims[0], statement: "<b>bold</b> statement" }],
  }],
});
assert.equal(hasLiveAttempt(allStatesView), true);
const allStatesMarkup = renderToStaticMarkup(
  <VerificationPanel loadStream={neverLoad} onCancel={() => {}} view={allStatesView} />,
);
for (const status of vk9CheckStatuses) {
  assert.match(allStatesMarkup, new RegExp(`data-check-status="${status}"`), status);
  assert.match(allStatesMarkup, new RegExp(`verification-panel__status--check-${status}`), status);
  assert.match(allStatesMarkup, new RegExp(CHECK_STATE_LABELS[status].replace(/[()]/g, "\\$&")), status);
}
for (const status of vk9ClaimStatuses) {
  assert.match(allStatesMarkup, new RegExp(`data-claim-status="${status}"`), status);
  assert.match(allStatesMarkup, new RegExp(`verification-panel__status--claim-${status}`), status);
}
for (const status of vk9GateStatuses) {
  assert.match(allStatesMarkup, new RegExp(`data-gate-status="${status}"`), status);
  assert.match(allStatesMarkup, new RegExp(`verification-panel__status--gate-${status}`), status);
}
for (const status of vk9AttemptStatuses) {
  assert.match(allStatesMarkup, new RegExp(`data-attempt-status="${status}"`), status);
  assert.match(allStatesMarkup, new RegExp(ATTEMPT_LABELS[status].replace(/[()]/g, "\\$&")), status);
}
assert.equal(new Set(allStatesMarkup.match(/data-check-status="[^"]+"/g)).size, vk9CheckStatuses.length);
assert.equal(new Set(allStatesMarkup.match(/data-gate-status="[^"]+"/g)).size, vk9GateStatuses.length);
assert.equal(new Set(Object.values(GATE_LABELS)).size, vk9GateStatuses.length);
assert.equal(new Set(Object.values(VIEW_STATE_LABELS)).size, 7);
assert.match(allStatesMarkup, /Blocking rollout — named protected requirements may fail Complete/);
assert.match(allStatesMarkup, /data-blocked-scopes="publication protected_requirement:req.blocked"/);
assert.match(allStatesMarkup, /data-warning="stale"/);
assert.match(allStatesMarkup, /data-cancellation-requested="true"/);
assert.match(allStatesMarkup, /data-sandbox-ready="false"/);
assert.match(allStatesMarkup, /data-evidence-flag="stdout_truncated"/);
assert.match(allStatesMarkup, /failure names truncated/);
assert.match(allStatesMarkup, /<button[^>]*>(?:<span>)?Cancel verification/);
assert.doesNotMatch(allStatesMarkup, /<button[^>]*disabled=""[^>]*>(?:<span>)?Cancel verification/);
// The satisfied gate names its limits and is never read as acceptance.
const satisfiedLabel = allStatesMarkup.match(/<span[^>]*data-gate-status="requirements_satisfied">([^<]*)</)[1];
assert.equal(satisfiedLabel, "Protected requirements satisfied (machine gate; not acceptance)");
assert.doesNotMatch(satisfiedLabel, /accepted|approved|safe/i);
assert.doesNotMatch(allStatesMarkup, /\baccepted\b|\bapproved\b|safe to merge/i);
// Hostile text is escaped and never becomes markup or a navigable URL.
assert.match(allStatesMarkup, /&lt;script&gt;alert\(1\)&lt;\/script&gt; toolchain/);
assert.doesNotMatch(allStatesMarkup, /<script>/);
assert.match(allStatesMarkup, /&lt;img src=x onerror=alert\(1\)&gt;/);
assert.doesNotMatch(allStatesMarkup, /<img/);
// Claim statements are prose from the reviewer; the panel shows only their count.
assert.doesNotMatch(allStatesMarkup, /<b>bold<\/b>/);
assert.doesNotMatch(allStatesMarkup, /href="javascript/);
assert.match(allStatesMarkup, /javascript:alert\(1\) unavailable/);
assert.doesNotMatch(allStatesMarkup, /verification-panel__raw/);

// 5. Non-available states render distinctly without inventing records.
const emptyOutput = { status: "skipped", gate_effect: "none", request_id: null, attempt_id: null, claim_assessments: {}, gate_decisions: {}, selected_gate_decisions: {}, check_status_counts: {}, blocked_scopes: [], authority: "evidence_only" };
const stateViews = {
  disabled: { mode: "disabled", gateEffect: "none", stepStatus: "completed", stepOutput: { ...emptyOutput, status: "disabled" } },
  skipped: { mode: "shadow", gateEffect: "none", stepStatus: "skipped", stepOutput: emptyOutput },
  pending: { mode: "shadow", gateEffect: "shadow", stepStatus: "running", stepOutput: { ...emptyOutput, status: "unknown", gate_effect: "shadow" } },
  unsupported: { mode: "shadow", gateEffect: "shadow", stepStatus: "completed", stepOutput: { ...emptyOutput, status: "unsupported", gate_effect: "shadow" } },
  infrastructure_error: { mode: "shadow", gateEffect: "shadow", stepStatus: "completed", stepOutput: { ...emptyOutput, status: "infrastructure_error", gate_effect: "shadow" } },
  not_verified: { mode: "shadow", gateEffect: "shadow", stepStatus: "completed", stepOutput: { ...emptyOutput, status: "completed", gate_effect: "shadow" } },
};
for (const [state, patch] of Object.entries(stateViews)) {
  const stateView = VerificationViewSchema.parse({
    ...rawView,
    ...patch,
    state,
    requests: [],
    overlays: [],
    textProjections: [],
    provenance: [],
    decisionDigest: null,
  });
  const markup = renderToStaticMarkup(<VerificationPanel view={stateView} />);
  assert.match(markup, new RegExp(`data-verification-state="${state}"`), state);
  assert.match(markup, new RegExp(VIEW_STATE_LABELS[state].replace(/[()]/g, "\\$&")), state);
  assert.match(markup, /data-no-records="true"/, state);
  assert.match(markup, /data-human-decision="none"/, state);
  assert.doesNotMatch(markup, /data-gate-status=/, state);
  if (state === "unsupported" || state === "infrastructure_error") {
    assert.match(markup, /No checks ran/, state);
  }
}
assert.match(renderToStaticMarkup(<VerificationPanel loading view={undefined} />), /Loading verification/);
assert.match(renderToStaticMarkup(<VerificationPanel error={new Error("boom")} view={undefined} />), /Verification records unavailable/);

// 6. The pipeline labels the verification step with the view state beside its own status.
const pipelineVerificationMarkup = renderToStaticMarkup(
  <Pipeline
    runStatus="completed"
    steps={[pipelineStep(5, "Code review", "completed"), pipelineStep(6, "Verification", "completed")]}
    verification={{ state: "available", gateEffect: "shadow" }}
  />,
);
assert.match(pipelineVerificationMarkup, /completed · shadow result/);
assert.equal(verificationStepLabel({ state: "available", gateEffect: "blocking" }), "blocking gate");
assert.equal(verificationStepLabel({ state: "infrastructure_error", gateEffect: "shadow" }), "infrastructure error");
assert.equal(verificationStepLabel({ state: "skipped", gateEffect: "none" }), "skipped");
assert.equal(verificationStepLabel(undefined), null);
const pipelineWithoutVerification = renderToStaticMarkup(
  <Pipeline runStatus="completed" steps={[pipelineStep(6, "Verification", "completed")]} />,
);
assert.doesNotMatch(pipelineWithoutVerification, /shadow result/);

// 7. Exact overlays join the DRAKON review by item and revision; unmapped stays run-level.
const joined = overlayForItem([{ requestId: "req-1", itemId: comparison.behaviors[0].id, overlay }], comparison.behaviors[0].id, parsedAfter);
assert.equal(joined, overlay);
assert.equal(overlayForItem([{ requestId: "req-1", itemId: "other-item", overlay }], comparison.behaviors[0].id, parsedAfter), null);
assert.equal(overlayForItem([{ requestId: "req-1", itemId: comparison.behaviors[0].id, overlay: { ...overlay, behaviorRevision: digest("9") } }], comparison.behaviors[0].id, parsedAfter), null);
assert.equal(overlayForItem(undefined, comparison.behaviors[0].id, parsedAfter), null);
assert.equal(findBehaviorStep(parsedAfter, "step_authorize_payment")?.id, "step_authorize_payment");
assert.equal(findBehaviorStep(parsedAfter, "decision_retryable")?.type, "decision");
assert.equal(findBehaviorStep(parsedAfter, "missing-step"), undefined);
assert.equal(findBehaviorStep(null, "step_authorize_payment"), undefined);
const reviewWithVerification = renderToStaticMarkup(
  <TextualBehaviorReview
    envelope={envelope}
    runId="run-current"
    verification={[{ requestId: "req-1", itemId: comparison.behaviors[0].id, overlay }]}
  />,
);
assert.match(reviewWithVerification, /data-overlays="diff verification"/);
assert.match(reviewWithVerification, /behavior-diagram__verification-inspector/);
assert.match(reviewWithVerification, /data-step-id="step_authorize_payment" data-verification-states="check:failed claim:supported"/);
const reviewWithoutVerification = renderToStaticMarkup(
  <TextualBehaviorReview envelope={envelope} runId="run-current" />,
);
assert.doesNotMatch(reviewWithoutVerification, /behavior-diagram__verification-inspector/);
assert.doesNotMatch(reviewWithoutVerification, /data-verification-states=/);

const reviewStep = (output) =>
  PipelineStepSchema.parse({ step: 5, name: "Code review", status: "completed", payload: { output } });
const truncatedUnits = truncatedReviewUnits([
  reviewStep({
    review_units: [
      { label: "components/CodeSnippet", challenge_truncated: true, tool_budget: 34 },
      { label: "components/Link", challenge_truncated: false, tool_budget: 25 },
    ],
  }),
]);
assert.deepEqual(truncatedUnits.map((unit) => unit.label), ["components/CodeSnippet"]);
assert.deepEqual(truncatedReviewUnits([]), []);

// Findings validation withheld sit apart from the reported list, each with its reason.
const withheld = withheldFindings([
  reviewStep({
    withheld_findings: [
      {
        reason: "unanchored",
        finding: { category: "correctness", severity: "high", summary: "In a context file." },
      },
      {
        reason: "unsupported",
        finding: {
          category: "correctness",
          severity: "low",
          explanation: "From memory.",
          evidence: [{ path: "a.ts", line: 3, quote: "x", status: "undelivered" }],
        },
      },
    ],
  }),
]);
assert.equal(withheld.length, 2);
assert.deepEqual(withheldFindings([]), []);
const withheldMarkup = renderToStaticMarkup(<WithheldFindings withheld={withheld} />);
assert.match(withheldMarkup, /<summary>Withheld by validation \(2\)<\/summary>/);
assert.match(withheldMarkup, /Withheld: not anchored on a line the pull request&#x27;s diff shows/);
assert.match(withheldMarkup, /no tool showed the reviewer that line/);
assert.equal(renderToStaticMarkup(<WithheldFindings withheld={[]} />), "");

// A review that fell short says how, above its findings.
const gaps = reviewGaps([
  reviewStep({
    gaps: [
      { code: "files_not_reviewed", count: 1, paths: ["src/a.ts"] },
      { code: "search_truncated", count: 2 },
      { code: "something_new" },
    ],
  }),
]);
const gapMarkup = renderToStaticMarkup(<ReviewGaps gaps={gaps} />);
assert.match(gapMarkup, /Review incomplete\./);
assert.match(gapMarkup, /files in scope got no clean or findings verdict: src\/a\.ts/);
assert.match(gapMarkup, /repository searches hit their result cap \(2\)/);
assert.match(gapMarkup, /something new/);
assert.equal(renderToStaticMarkup(<ReviewGaps gaps={[]} />), "");
assert.deepEqual(truncatedReviewUnits([reviewStep({ review_units: "not a list" })]), []);
const truncatedMarkup = renderToStaticMarkup(
  <TruncatedReviewUnits onRerun={() => {}} units={truncatedUnits} />,
);
assert.match(truncatedMarkup, /Refutation cut short/);
assert.match(truncatedMarkup, /ran out of tool calls in one review unit/);
assert.match(truncatedMarkup, /<code>components\/CodeSnippet<\/code>/);
assert.match(truncatedMarkup, /34 tool calls/);
assert.match(truncatedMarkup, /Re-run this unit/);
assert.doesNotMatch(truncatedMarkup, /components\/Link/);
assert.equal(
  renderToStaticMarkup(<TruncatedReviewUnits onRerun={() => {}} units={[]} />),
  "",
);

const snapshotStep = (output) =>
  PipelineStepSchema.parse({ step: 2, name: "Fetch Revision Snapshots", status: "completed", payload: { output } });
const profileSummary = reviewProfileSummary([
  snapshotStep({ review_profile: { name: "acme-storefront", sha: "a".repeat(64), sources: ["acme-storefront.toml"], depth: "balanced" } }),
  reviewStep({ review_units: [] }),
]);
assert.equal(profileSummary?.name, "acme-storefront");
assert.equal(profileSummary?.depth, "balanced");
assert.equal(reviewProfileSummary([reviewStep({ review_units: [] })]), undefined);

console.log("behavior review tests passed");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
