import { Card, PageHeader } from "@mildford/ui";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useReducer, useState } from "react";
import { programApi } from "../api/programClient";
import type { ProgramCapabilities, TransactionOutcome } from "../api/programSchemas";
import { ApiState } from "../components/ApiState";
import { BehaviorDiagram } from "../components/BehaviorDiagram";
import { GestureControls } from "../components/program/GestureControls";
import {
  ComparisonView,
  ConflictPanel,
  DraftPanel,
  HistoryPanel,
  ReconciliationPanel,
  ambiguousStepIds,
} from "../components/program/ProgramPanels";
import type { PointerKind } from "../editor/commands";
import { draftReducer, draftSubmission, emptyDraft } from "../editor/draft";
import { GestureError, type Anchor, type Gesture } from "../editor/gestures";
import { unwrap } from "./ProjectsPage";

/** The graphical editor exists only when the server reports it enabled. */
export function editorAvailable(capabilities: ProgramCapabilities | undefined): boolean {
  return capabilities?.graphicalEditorEnabled === true;
}

type ComparisonKind = "current_vs_desired" | "source_vs_current" | "source_vs_desired";

function newTransactionId(): string {
  const random = typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID().replace(/-/g, "").slice(0, 24)
    : Math.random().toString(16).slice(2, 26);
  return `tx_${random}`;
}

export function BehaviorEditorPage({ projectId, behaviorId }: { projectId: string; behaviorId: string }) {
  const queryClient = useQueryClient();
  const [pointer, setPointer] = useState<PointerKind>("desired");
  const [editing, setEditing] = useState(false);
  const [selectedStepId, setSelectedStepId] = useState<string | null>(null);
  const [pendingAnchor, setPendingAnchor] = useState<Anchor | null>(null);
  const [moveSourceId, setMoveSourceId] = useState<string | null>(null);
  const [outcome, setOutcome] = useState<TransactionOutcome | null>(null);
  const [rejection, setRejection] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);
  const [comparisonKind, setComparisonKind] = useState<ComparisonKind>("current_vs_desired");
  const [draft, dispatch] = useReducer(draftReducer, emptyDraft("desired", "0".repeat(64)));

  const capabilities = useQuery({
    queryKey: ["program", "capabilities"],
    queryFn: () => unwrap(programApi.capabilities()),
  });
  const history = useQuery({
    queryKey: ["program", "history", projectId, behaviorId],
    queryFn: () => unwrap(programApi.history(projectId, behaviorId)),
  });
  const reconciliations = useQuery({
    queryKey: ["program", "reconciliations", projectId],
    queryFn: () => unwrap(programApi.reconciliations(projectId)),
  });
  const [current, desired] = history.data?.pointers ?? [null, null];
  const selectedPointer = pointer === "desired" ? desired ?? current : current;
  const revision = useQuery({
    enabled: Boolean(selectedPointer),
    queryKey: ["program", "revision", projectId, behaviorId, selectedPointer?.revision],
    queryFn: () => unwrap(programApi.revision(projectId, behaviorId, selectedPointer!.revision)),
  });
  const latestPromotion = [...(history.data?.promotions ?? [])].reverse().find((p) => p.runId !== null);
  const comparison = useQuery({
    queryKey: ["program", "comparison", projectId, behaviorId, comparisonKind, selectedPointer?.revision],
    enabled: Boolean(history.data) && (comparisonKind === "current_vs_desired" || Boolean(latestPromotion)),
    queryFn: () =>
      unwrap(
        programApi.compare(projectId, behaviorId, {
          kind: comparisonKind,
          runId: latestPromotion?.runId ?? undefined,
          contentSha: latestPromotion?.comparisonContentSha,
          itemId: latestPromotion?.comparisonItemId,
        }),
      ),
  });

  const model = revision.data?.body ?? null;
  const editorEnabled = editorAvailable(capabilities.data);

  const resetTargets = () => {
    setPendingAnchor(null);
    setMoveSourceId(null);
  };

  const startEditing = () => {
    if (!selectedPointer) return;
    // A draft is bound to one exact pointer revision; entering edit mode starts it over.
    dispatch({ type: "start", pointer, baseRevision: selectedPointer.revision });
    setEditing(true);
    setOutcome(null);
    setRejection(null);
  };

  const addGesture = (gesture: Gesture) => {
    if (!model) return;
    try {
      dispatch({ type: "add", model, gesture });
      setOutcome(null);
      setRejection(null);
    } catch (error) {
      setRejection(error instanceof GestureError ? error.code : "invalid_gesture");
    }
    resetTargets();
  };

  const validate = async () => {
    const result = await programApi.validate(projectId, behaviorId, draftSubmission(draft, newTransactionId()));
    if (result.ok) {
      setOutcome(result.data.outcome);
      setRejection(null);
      setConflict(false);
    } else {
      setOutcome(result.outcome ?? null);
      setRejection(result.code);
      setConflict(result.code === "stale_base");
    }
  };

  const commit = async () => {
    const result = await programApi.apply(projectId, behaviorId, draftSubmission(draft, newTransactionId()));
    if (result.ok) {
      setOutcome(result.data.outcome);
      dispatch({ type: "discard" });
      setEditing(false);
      await queryClient.invalidateQueries({ queryKey: ["program"] });
    } else {
      setRejection(result.code);
      setConflict(result.code === "stale_base" || result.code === "pointer_conflict");
    }
  };

  const rebase = async () => {
    // Reload the latest pointer and revision, rebuild the same gestures against it, and ask
    // the API to validate again. Nothing is committed or merged automatically.
    const latest = await unwrap(programApi.history(projectId, behaviorId));
    const latestPointer = pointer === "desired" ? latest.pointers[1] ?? latest.pointers[0] : latest.pointers[0];
    if (!latestPointer) return;
    const latestRevision = await unwrap(programApi.revision(projectId, behaviorId, latestPointer.revision));
    try {
      dispatch({ type: "rebase", model: latestRevision.body, baseRevision: latestPointer.revision });
      setConflict(false);
      setRejection(null);
    } catch (error) {
      setRejection(error instanceof GestureError ? error.code : "rebase_failed");
    }
    await queryClient.invalidateQueries({ queryKey: ["program"] });
  };

  const discardAfterConflict = async () => {
    // The draft was bound to a revision the pointer no longer selects. Leave edit mode and
    // reload, so the next draft starts from the latest revision instead of conflicting again.
    dispatch({ type: "discard" });
    setConflict(false);
    setOutcome(null);
    setRejection(null);
    setEditing(false);
    resetTargets();
    await queryClient.invalidateQueries({ queryKey: ["program"] });
  };

  const undo = async (transactionId: string) => {
    const inverse = await programApi.undo(projectId, behaviorId, transactionId);
    if (!inverse.ok) {
      setRejection(inverse.code);
      return;
    }
    const validated = await programApi.validate(projectId, behaviorId, inverse.data.transaction);
    if (!validated.ok) {
      setRejection(validated.code);
      setConflict(validated.code === "stale_base");
      return;
    }
    const applied = await programApi.apply(projectId, behaviorId, inverse.data.transaction);
    if (!applied.ok) setRejection(applied.code);
    await queryClient.invalidateQueries({ queryKey: ["program"] });
  };

  const ambiguity = ambiguousStepIds(reconciliations.data ?? [], behaviorId, model);

  return (
    <>
      <PageHeader
        className="page-header"
        description="Corrections are typed command transactions validated by the API. Layout is never saved."
        eyebrow="Behavior"
        title={history.data?.behavior.title ?? behaviorId}
      />
      <div className="program-editor">
        {history.isError && <ApiState error={history.error} />}
        <Card className="content-card" padding="spacious">
          <div className="section-actions" role="group" aria-label="Pointer">
            {(["current", "desired"] as const).map((kind) => (
              <button aria-pressed={pointer === kind} key={kind} onClick={() => { setPointer(kind); setEditing(false); }} type="button">
                {kind === "current" ? "Accepted current" : "Approved desired"}
              </button>
            ))}
            {editorEnabled && !editing && (
              <button disabled={!capabilities.data?.writesEnabled || !selectedPointer} onClick={startEditing} type="button">
                Edit {pointer}
              </button>
            )}
            {editing && <button onClick={() => { setEditing(false); resetTargets(); dispatch({ type: "discard" }); }} type="button">Leave edit mode</button>}
          </div>
          {!editorEnabled && capabilities.data && (
            <p role="note">
              The graphical editor is disabled on this installation. Every correction remains
              available through the API and `speccircuit-program`.
            </p>
          )}
          {ambiguity.size > 0 && (
            <p role="note" data-ambiguity="open">
              Unresolved reconciliation ambiguity affects {ambiguity.size} steps of this behavior.
            </p>
          )}
          {model && (
            <BehaviorDiagram
              editor={
                editing && editorEnabled
                  ? { onAnchor: (anchor) => setPendingAnchor(anchor), ambiguousStepIds: ambiguity }
                  : { ambiguousStepIds: ambiguity }
              }
              model={model}
              onSelectStep={(stepId) => {
                setSelectedStepId(stepId);
                setPendingAnchor(null);
              }}
              selectedStepId={selectedStepId ?? undefined}
            />
          )}
        </Card>
        {editing && model && (
          <GestureControls
            model={model}
            moveSourceId={moveSourceId}
            onCancel={resetTargets}
            onGesture={addGesture}
            onStartMove={(stepId) => setMoveSourceId(stepId)}
            pendingAnchor={pendingAnchor}
            selectedStepId={selectedStepId}
          />
        )}
        {editing && (
          <DraftPanel
            draft={draft}
            onCommit={commit}
            onDiscard={() => { dispatch({ type: "discard" }); setOutcome(null); setRejection(null); }}
            onUndoLast={() => dispatch({ type: "undoLast" })}
            onValidate={validate}
            outcome={outcome}
            rejection={rejection}
          />
        )}
        {conflict && <ConflictPanel onDiscard={discardAfterConflict} onRebase={rebase} />}
        <Card className="content-card" padding="spacious">
          <div className="section-actions" role="group" aria-label="Three-way comparison">
            {(
              [
                ["current_vs_desired", "Current vs desired"],
                ["source_vs_current", "Reviewed source vs current"],
                ["source_vs_desired", "Reviewed source vs desired"],
              ] as const
            ).map(([kind, label]) => (
              <button
                aria-pressed={comparisonKind === kind}
                disabled={kind !== "current_vs_desired" && !latestPromotion}
                key={kind}
                onClick={() => setComparisonKind(kind)}
                type="button"
              >
                {label}
              </button>
            ))}
          </div>
          {comparison.data && <ComparisonView comparison={comparison.data} />}
          {comparison.isError && <ApiState error={comparison.error} label="Comparison unavailable" />}
        </Card>
        {history.data && (
          <HistoryPanel history={history.data} onUndo={capabilities.data?.writesEnabled ? undo : undefined} />
        )}
        <ReconciliationPanel
          onResolve={async (view, candidate, decision, rationale) => {
            const result = await programApi.resolve(projectId, view.reconciliation.reconciliationId, candidate.candidateId, {
              decision,
              ...(rationale ? { rationale } : {}),
              ...(candidate.analyzed.length > 1 ? { comparisonItemId: candidate.analyzed[0].comparisonItemId } : {}),
              ...(candidate.persistent.length > 1 ? { projectBehaviorId: behaviorId } : {}),
            });
            if (!result.ok) setRejection(result.code);
            await queryClient.invalidateQueries({ queryKey: ["program"] });
          }}
          views={(reconciliations.data ?? []).filter((view) =>
            view.candidates.some((candidate) =>
              candidate.persistent.some((side) => side.projectBehaviorId === behaviorId) ||
              candidate.kind === "new",
            ),
          )}
        />
      </div>
    </>
  );
}
