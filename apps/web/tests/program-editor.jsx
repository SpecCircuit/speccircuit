import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { renderToStaticMarkup } from "react-dom/server";
import {
  HistorySchema,
  OutcomeEnvelopeSchema,
  ProgramCapabilitiesSchema,
  ProjectDetailSchema,
  ProjectSchema,
  BehaviorSummarySchema,
  PublicationPlanSchema,
  PublicationRecordSchema,
  PublicationRecordsSchema,
  ReconciliationViewSchema,
  ResolutionResponseSchema,
  RevisionRecordSchema,
  SemanticComparisonSchema,
  UndoResponseSchema,
} from "../src/api/programSchemas.ts";
import { assertSemanticBody, PresentationLeakError } from "../src/api/programClient.ts";
import {
  BehaviorCommandSchema,
  FORBIDDEN_REQUEST_KEYS,
  TransactionSubmissionSchema,
  forbiddenKeysIn,
} from "../src/editor/commands.ts";
import { buildGesture, buildGestures, GestureError } from "../src/editor/gestures.ts";
import { draftReducer, draftSubmission, emptyDraft } from "../src/editor/draft.ts";
import { BehaviorDiagram } from "../src/components/BehaviorDiagram.tsx";
import { compileBehaviorDiagramLayout } from "../src/components/behaviorDiagramLayout.ts";
import {
  ALLOWED_DECISIONS,
  CANDIDATE_STATUS_LABELS,
  ComparisonView,
  ConflictPanel,
  DraftPanel,
  HistoryPanel,
  PUBLICATION_STATE_LABELS,
  PublicationPanel,
  ReconciliationPanel,
  ambiguousStepIds,
} from "../src/components/program/ProgramPanels.tsx";
import { GestureControls, draftStepFor } from "../src/components/program/GestureControls.tsx";
import { editorAvailable } from "../src/pages/BehaviorEditorPage.tsx";

const root = process.cwd();
const load = (relative) => JSON.parse(readFileSync(path.resolve(root, relative), "utf8"));

async function main() {
  // --- Builders reproduce the Python parity fixture exactly ----------
  const parity = load("../../tests/fixtures/program/parity/gestures.json");
  assert.deepEqual(buildGestures(parity.model, parity.gestures), parity.commands);
  for (const command of parity.commands) BehaviorCommandSchema.parse(command);

  // --- Golden commands for every gesture kind ------------------------------------
  const golden = load("tests/fixtures/gesture-commands.json");
  const built = buildGestures(golden.model, golden.gestures);
  assert.deepEqual(built, golden.commands);
  const kinds = new Set(golden.gestures.map((gesture) => gesture.kind));
  for (const kind of ["insertStep", "editStep", "removeStep", "moveStep", "replaceDecisionBranch", "editBehavior"]) {
    assert.ok(kinds.has(kind), `golden fixture covers ${kind}`);
  }
  const insertedKinds = new Set(
    golden.gestures.filter((gesture) => gesture.kind === "insertStep").map((gesture) => gesture.input.type),
  );
  assert.deepEqual([...insertedKinds].sort(), ["action", "call", "decision", "loop", "outcome"]);
  for (const command of built) BehaviorCommandSchema.parse(command);

  // Invalid gestures fail with typed codes and build nothing.
  const model = golden.model;
  const body = { kind: "behavior_body" };
  const expectCode = (gesture, code) => {
    assert.throws(() => buildGesture(model, gesture, "gesture-x"), (error) => error instanceof GestureError && error.code === code);
  };
  expectCode({ kind: "removeStep", target: { stepId: "step_missing" } }, "unknown_target");
  expectCode({ kind: "editStep", target: { stepId: "step_validate" }, input: { stepType: "loop", title: "x" } }, "step_type_mismatch");
  expectCode({ kind: "editStep", target: { stepId: "step_validate" }, input: { stepType: "action" } }, "empty_patch");
  expectCode({ kind: "moveStep", target: { stepId: "loop_retry", anchor: { sequence: { kind: "loop_body", loopId: "loop_retry" }, index: 0 } } }, "cycle");
  expectCode({ kind: "moveStep", target: { stepId: "decision_auth", anchor: { sequence: { kind: "loop_body", loopId: "loop_retry" }, index: 0 } } }, "cycle");
  expectCode({ kind: "moveStep", target: { stepId: "step_validate", anchor: { sequence: body, index: 1 } } }, "no_change");
  expectCode({ kind: "insertStep", target: { anchor: { sequence: body, index: 9 } }, input: { type: "action", title: "x" } }, "index_out_of_range");
  expectCode({ kind: "insertStep", target: { anchor: { sequence: { kind: "loop_body", loopId: "decision_auth" }, index: 0 } }, input: { type: "action", title: "x" } }, "unknown_target");
  expectCode({ kind: "replaceDecisionBranch", target: { decisionId: "step_validate", branch: "yes" }, input: { steps: [] } }, "step_type_mismatch");
  expectCode({ kind: "editBehavior", target: {}, input: {} }, "empty_patch");

  // --- Draft: a pure command list; no revision, no diff, reload loses only the draft ------
  const base = "a".repeat(64);
  let draft = emptyDraft("desired", base);
  draft = draftReducer(draft, { type: "add", model, gesture: golden.gestures[0] });
  draft = draftReducer(draft, { type: "add", model, gesture: golden.gestures[6] });
  assert.deepEqual(draft.commands.map((c) => c.commandId), ["gesture-1", "gesture-2"]);
  assert.equal(Object.keys(draft).includes("revision"), false);
  draft = draftReducer(draft, { type: "undoLast" });
  assert.deepEqual(draft.commands.map((c) => c.commandId), ["gesture-1"]);
  draft = draftReducer(draft, { type: "add", model, gesture: golden.gestures[6] });
  assert.deepEqual(draft.commands.map((c) => c.commandId), ["gesture-1", "gesture-2"]);
  const rebased = draftReducer(draft, { type: "rebase", model, baseRevision: "b".repeat(64) });
  assert.equal(rebased.baseRevision, "b".repeat(64));
  assert.deepEqual(rebased.commands, draft.commands);
  assert.equal(draftReducer(draft, { type: "discard" }).commands.length, 0);
  assert.equal(draftReducer(draft, { type: "start", pointer: "current", baseRevision: base }).pointer, "current");
  const submission = draftSubmission(draft, "tx_web_1", "Fix the decision wording");
  TransactionSubmissionSchema.parse(submission);
  assert.deepEqual(Object.keys(submission).sort(), ["baseRevision", "commands", "rationale", "targetPointer", "transactionId"]);

  // --- No presentation state can reach a request body ---------------------
  for (const key of ["x", "y", "layout", "viewport", "zoom", "selection", "renderer", "collapsed"]) {
    assert.ok(FORBIDDEN_REQUEST_KEYS.includes(key), `${key} is forbidden`);
  }
  const everySubmission = [
    submission,
    draftSubmission({ ...emptyDraft("current", base), commands: built }, "tx_all"),
    draftSubmission({ ...emptyDraft("desired", base), commands: parity.commands }, "tx_parity"),
  ];
  for (const body of everySubmission) {
    assert.deepEqual(forbiddenKeysIn(body), []);
    assertSemanticBody(body);
  }
  const anchorLayout = compileBehaviorDiagramLayout(parity.model);
  const anchor = anchorLayout.sequenceAnchors[0];
  const fromAnchor = buildGesture(parity.model, { kind: "insertStep", target: { anchor: { sequence: anchor.sequence, index: anchor.index } }, input: { type: "action", title: "Anchored" } }, "gesture-9");
  assert.deepEqual(forbiddenKeysIn(fromAnchor), []);
  assert.deepEqual(Object.keys(fromAnchor[0]).sort(), ["commandId", "index", "sequence", "step", "type"]);
  assert.deepEqual(forbiddenKeysIn({ commands: [{ x: 1, layout: {} }], viewport: { zoom: 2 } }).sort(), [
    "$.commands[0].layout",
    "$.commands[0].x",
    "$.viewport",
    "$.viewport.zoom",
  ]);
  assert.throws(() => assertSemanticBody({ selection: "step_a" }), PresentationLeakError);
  assert.throws(() => TransactionSubmissionSchema.parse({ ...submission, layout: { x: 1 } }));
  assert.throws(() => BehaviorCommandSchema.parse({ ...parity.commands[0], viewport: {} }));

  // --- Strict wire schemas parse real API responses -----------------------------------------
  const api = load("tests/fixtures/program-api.json");
  ProgramCapabilitiesSchema.parse(api.capabilities);
  api.projects.forEach((project) => ProjectSchema.parse(project));
  ProjectDetailSchema.parse(api.project);
  api.behaviors.forEach((behavior) => BehaviorSummarySchema.parse(behavior));
  const history = HistorySchema.parse(api.history);
  RevisionRecordSchema.parse(api.revision);
  const validated = OutcomeEnvelopeSchema.parse(api.validate).outcome;
  const applied = OutcomeEnvelopeSchema.parse(api.apply).outcome;
  const stale = OutcomeEnvelopeSchema.parse(api.staleRejection).outcome;
  assert.equal(validated.status, "valid");
  assert.equal(applied.status, "applied");
  assert.equal(stale.rejectionCode, "stale_base");
  UndoResponseSchema.parse(api.undo);
  const comparison = SemanticComparisonSchema.parse(api.comparison);
  const views = api.reconciliations.map((view) => ReconciliationViewSchema.parse(view));
  const plan = PublicationPlanSchema.parse(api.preview);
  const publishRecords = PublicationRecordsSchema.parse(api.publish).records;
  api.publications.forEach((record) => PublicationRecordSchema.parse(record));
  ResolutionResponseSchema.parse(api.resolution);
  assert.throws(() => HistorySchema.parse({ ...api.history, layout: {} }));
  assert.throws(() => ProgramCapabilitiesSchema.parse({ ...api.capabilities, extra: true }));
  assert.equal(editorAvailable(api.capabilities), true);
  assert.equal(editorAvailable({ ...api.capabilities, graphicalEditorEnabled: false }), false);
  assert.equal(editorAvailable(undefined), false);

  // --- Panels: every state renders distinctly with text labels -----------------------------
  const historyMarkup = renderToStaticMarkup(<HistoryPanel history={history} onUndo={() => {}} />);
  assert.match(historyMarkup, /data-panel="history"/);
  assert.match(historyMarkup, /data-origin="promotion"/);
  assert.match(historyMarkup, /data-transaction-status="applied"/);
  assert.match(historyMarkup, /Undo \(prepare inverse transaction\)/);
  assert.match(historyMarkup, /data-transaction-status="rejected"/);
  assert.match(historyMarkup, /stale base/);

  const draftValid = renderToStaticMarkup(<DraftPanel draft={draft} outcome={validated} rejection={null} />);
  assert.match(draftValid, /data-outcome="valid"/);
  assert.match(draftValid, /Valid \(not committed\)/);
  assert.match(draftValid, /Semantic changes computed by the API/);
  assert.doesNotMatch(draftValid, /<button disabled="" type="button">Commit<\/button>/);
  const draftRejected = renderToStaticMarkup(<DraftPanel draft={draft} outcome={stale} rejection="stale_base" />);
  assert.match(draftRejected, /role="alert"/);
  assert.match(draftRejected, /<button disabled="" type="button">Commit<\/button>/);
  const conflictMarkup = renderToStaticMarkup(<ConflictPanel />);
  assert.match(conflictMarkup, /Reload latest and re-validate draft/);
  assert.match(conflictMarkup, /nothing\s+is merged automatically/);

  const reconciliationMarkup = renderToStaticMarkup(<ReconciliationPanel onResolve={() => {}} views={views} />);
  assert.match(reconciliationMarkup, /data-candidate-kind="rename"/);
  assert.match(reconciliationMarkup, /Ambiguous — needs a human decision/);
  assert.match(reconciliationMarkup, /Record decision/);
  const advisoryView = {
    ...views[0],
    candidates: [{ ...views[0].candidates[0], status: "ambiguous", advisory: true, rationaleCodes: ["model_proposed"] }],
  };
  assert.match(renderToStaticMarkup(<ReconciliationPanel views={[advisoryView]} />), /Advisory \(model-proposed; cannot resolve itself\)/);
  for (const [status, label] of Object.entries(CANDIDATE_STATUS_LABELS)) {
    const view = { ...views[0], candidates: [{ ...views[0].candidates[0], status }] };
    assert.ok(renderToStaticMarkup(<ReconciliationPanel views={[view]} />).includes(label), status);
  }
  assert.deepEqual(ALLOWED_DECISIONS.exact, []);
  assert.deepEqual(ALLOWED_DECISIONS.missing, ["retire", "dismiss"]);

  const publicationMarkup = renderToStaticMarkup(<PublicationPanel plan={plan} records={publishRecords} />);
  assert.match(publicationMarkup, /Preview \(nothing posted\)/);
  assert.match(publicationMarkup, new RegExp(`data-plan-digest="${plan.planDigest}"`));
  assert.match(publicationMarkup, /Neutral \(informational\)/);
  for (const [state, label] of Object.entries(PUBLICATION_STATE_LABELS)) {
    const record = { ...publishRecords[0], state, refusal: state === "refused" ? "writes_disabled" : null };
    const markup = renderToStaticMarkup(<PublicationPanel plan={null} records={[record]} />);
    assert.ok(markup.includes(`data-publication-state="${state}"`) && markup.includes(label), state);
  }
  const comparisonMarkup = renderToStaticMarkup(<ComparisonView comparison={comparison} />);
  assert.match(comparisonMarkup, /data-comparison-kind="current_vs_desired"/);
  assert.match(comparisonMarkup, /coverage not recorded/);
  const ambiguousComparison = { ...comparison, ambiguityCandidateIds: ["cand_x"] };
  assert.match(renderToStaticMarkup(<ComparisonView comparison={ambiguousComparison} />), /unresolved ambiguity \(not conformance\)/);
  const partialComparison = {
    ...comparison,
    coverage: {
      partial: true,
      requestedPaths: 12,
      collectedPaths: 10,
      omittedByReason: { limit: 2 },
      fileLimitReached: true,
      providerTreeTruncated: false,
      providerCompareTruncated: false,
      unresolvedImports: 0,
    },
  };
  const partialMarkup = renderToStaticMarkup(<ComparisonView comparison={partialComparison} />);
  assert.match(partialMarkup, /data-coverage="partial"/);
  assert.match(partialMarkup, /coverage partial \(10 of 12 paths\)/);
  assert.doesNotMatch(partialMarkup, /coverage complete/);
  const unrecorded = renderToStaticMarkup(
    <ComparisonView comparison={{ ...comparison, coverage: null, coverageDigest: null }} />,
  );
  assert.match(unrecorded, /coverage not recorded \(treat as partial\)/);

  // --- Ambiguity markers on affected steps; edit mode is explicit ----------------
  const behaviorId = history.behavior.projectBehaviorId;
  const revisionModel = api.revision.body;
  const ambiguityViews = views.map((view) => ({
    ...view,
    candidates: view.candidates.map((candidate) => ({ ...candidate, status: "ambiguous" })),
  }));
  const marked = ambiguousStepIds(ambiguityViews, behaviorId, revisionModel);
  assert.ok(marked.has(revisionModel.body[0].id));
  const resolvedViews = views.map((view) => ({
    ...view,
    candidates: view.candidates.map((candidate) => ({ ...candidate, status: "resolved" })),
  }));
  assert.equal(ambiguousStepIds(resolvedViews, behaviorId, revisionModel).size, 0, "resolved candidates mark nothing");
  const stepMatched = ambiguousStepIds(
    [{ ...ambiguityViews[0], candidates: [{ ...ambiguityViews[0].candidates[0], stepMatches: [{ persistentStepId: "only_this", analyzedStepId: "x" }] }] }],
    behaviorId,
    revisionModel,
  );
  assert.deepEqual([...stepMatched], ["only_this"]);

  const inert = renderToStaticMarkup(<BehaviorDiagram model={revisionModel} />);
  assert.match(inert, /data-editing="disabled"/);
  assert.doesNotMatch(inert, /Insert a step/);
  const display = renderToStaticMarkup(<BehaviorDiagram editor={{ ambiguousStepIds: marked }} model={revisionModel} />);
  assert.match(display, /data-ambiguity="open"/);
  assert.match(display, /Unresolved reconciliation ambiguity/);
  assert.match(display, /data-overlays="ambiguity"/);
  assert.doesNotMatch(display, /data-editing="enabled"/);
  const editing = renderToStaticMarkup(<BehaviorDiagram editor={{ onAnchor: () => {}, ambiguousStepIds: marked }} model={revisionModel} />);
  assert.match(editing, /data-editing="enabled"/);
  assert.match(editing, /aria-label="Insert a step in the behavior body at position 1"/);
  assert.match(editing, /<button[^>]*behavior-diagram__anchor--editable/);

  // --- Gesture controls are keyboard-accessible forms that only emit gestures --------------
  const insertControls = renderToStaticMarkup(
    <GestureControls model={golden.model} moveSourceId={null} onCancel={() => {}} onGesture={() => {}} onStartMove={() => {}} pendingAnchor={{ sequence: body, index: 1 }} selectedStepId={null} />,
  );
  assert.match(insertControls, /aria-label="Insert a step"/);
  assert.match(insertControls, /Insert into the behavior body at position 2/);
  const decisionControls = renderToStaticMarkup(
    <GestureControls model={golden.model} moveSourceId={null} onCancel={() => {}} onGesture={() => {}} onStartMove={() => {}} pendingAnchor={null} selectedStepId="decision_auth" />,
  );
  assert.match(decisionControls, /Condition \(question\)/);
  assert.match(decisionControls, /Replace branch/);
  assert.match(decisionControls, /Remove step/);
  const loopControls = renderToStaticMarkup(
    <GestureControls model={golden.model} moveSourceId={null} onCancel={() => {}} onGesture={() => {}} onStartMove={() => {}} pendingAnchor={null} selectedStepId="loop_retry" />,
  );
  assert.match(loopControls, /Loop condition/);
  const moveControls = renderToStaticMarkup(
    <GestureControls model={golden.model} moveSourceId="step_done" onCancel={() => {}} onGesture={() => {}} onStartMove={() => {}} pendingAnchor={{ sequence: body, index: 0 }} selectedStepId={null} />,
  );
  assert.match(moveControls, /Move here/);
  assert.deepEqual(draftStepFor("decision", "Ok?", ""), { type: "decision", question: "Ok?", yes: [{ type: "action", title: "Continue" }], no: [] });
  assert.deepEqual(draftStepFor("loop", "Poll", "Check"), { type: "loop", title: "Poll", body: [{ type: "action", title: "Check" }] });

  // --- Hostile content renders as text --------------------------------------------------------
  const hostile = "<script>alert(1)</script> <img src=x onerror=alert(2)>";
  const hostileHistory = {
    ...history,
    behavior: { ...history.behavior, title: hostile },
    transactions: history.transactions.map((item) => ({ ...item, transaction: { ...item.transaction, rationale: hostile } })),
  };
  const hostileMarkup = [
    renderToStaticMarkup(<HistoryPanel history={hostileHistory} />),
    renderToStaticMarkup(<PublicationPanel plan={{ ...plan, artifacts: plan.artifacts.map((a) => ({ ...a, payload: { ...a.payload, summary: hostile, title: hostile.slice(0, 100) } })) }} records={[]} />),
    renderToStaticMarkup(<BehaviorDiagram model={{ ...revisionModel, title: hostile }} />),
  ].join("\n");
  assert.doesNotMatch(hostileMarkup, /<script>alert/);
  assert.doesNotMatch(hostileMarkup, /<img src=x/);
  assert.match(hostileMarkup, /&lt;script&gt;/);

  // --- A 120-node behavior stays interactive for gesture building --------------------------
  const wide = {
    ...golden.model,
    body: Array.from({ length: 120 }, (_, index) => ({
      type: "action", id: `s_${index}`, title: `Step ${index}`, intent: null, invariants: [], sourceRefs: [], confidence: null, acceptanceCriteria: [],
    })),
  };
  const started = performance.now();
  let wideDraft = emptyDraft("desired", base);
  for (let index = 0; index < 100; index += 1) {
    wideDraft = draftReducer(wideDraft, { type: "add", model: wide, gesture: { kind: "moveStep", target: { stepId: `s_${index}`, anchor: { sequence: body, index: 120 } } } });
  }
  for (let index = 0; index < 100; index += 1) {
    wideDraft = draftReducer(wideDraft, { type: "add", model: wide, gesture: { kind: "insertStep", target: { anchor: { sequence: body, index } }, input: { type: "action", title: `New ${index}` } } });
  }
  const wideEditing = renderToStaticMarkup(<BehaviorDiagram editor={{ onAnchor: () => {} }} model={wide} />);
  const elapsed = performance.now() - started;
  assert.equal(wideDraft.commands.length, 200);
  assert.equal(wideDraft.commands[0].targetIndex, 119);
  assert.ok((wideEditing.match(/behavior-diagram__anchor--editable/g) ?? []).length >= 120);
  assert.ok(elapsed < 1_500, `120-node gesture building took ${elapsed.toFixed(0)}ms`);

  console.log("program editor tests passed");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
