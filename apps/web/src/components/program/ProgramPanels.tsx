import { useId, useState } from "react";
import type { BehaviorModel, BehaviorStep } from "../../api/schemas";
import type {
  Candidate,
  History,
  PublicationPlan,
  PublicationRecord,
  ReconciliationView,
  SemanticComparison,
  TransactionOutcome,
} from "../../api/programSchemas";
import type { DraftState } from "../../editor/draft";

/**
 * Presentational panels of the DRAKON corrective editor. Every state has a text label (never
 * color alone) and all text — titles, rationale, payloads — renders as text, never HTML.
 */

export const OUTCOME_LABELS: Record<TransactionOutcome["status"], string> = {
  valid: "Valid (not committed)",
  applied: "Applied",
  rejected: "Rejected",
};

export const CANDIDATE_STATUS_LABELS: Record<Candidate["status"], string> = {
  reconciled: "Reconciled automatically",
  ambiguous: "Ambiguous — needs a human decision",
  resolved: "Resolved by a human",
  dismissed: "Dismissed by a human",
};

export const PUBLICATION_STATE_LABELS: Record<PublicationRecord["state"], string> = {
  pending: "Pending",
  published: "Published",
  superseded: "Superseded by a newer comparison",
  stale: "Stale — the pull request head moved",
  failed: "Failed",
  refused: "Refused",
};

export const CONCLUSION_LABELS: Record<PublicationRecord["conclusion"], string> = {
  neutral: "Neutral (informational)",
  success: "Success (protected requirements only)",
  failure: "Failure (protected requirements only)",
};

export const REJECTION_LABELS: Record<string, string> = {
  stale_base: "The pointer moved since this draft started (stale base).",
  pointer_conflict: "Another change moved the pointer at the same time.",
  invalid_command: "A command is not valid for this behavior.",
  unknown_target: "A command targets a step that does not exist.",
  depth_limit: "The result would nest too deeply.",
  step_limit: "The result would have too many steps.",
  replacement_forbidden: "Whole-behavior replacement is not allowed from the editor.",
  transaction_id_conflict: "This transaction ID was already used for different commands.",
  writes_disabled: "Program writes are disabled by configuration.",
  access_lost: "Repository access was lost; history is hidden.",
  operator_required: "No operator is configured for attribution.",
};

/** Decisions the server accepts per candidate kind (mirrors `ResolutionService`). */
export const ALLOWED_DECISIONS: Record<Candidate["kind"], Array<"accept_candidate" | "treat_as_new" | "retire" | "dismiss">> = {
  exact: [],
  lineage: [],
  rename: ["accept_candidate", "treat_as_new", "dismiss"],
  split: ["accept_candidate", "treat_as_new", "dismiss"],
  merge: ["accept_candidate", "dismiss"],
  collision: ["accept_candidate", "treat_as_new", "dismiss"],
  missing: ["retire", "dismiss"],
  new: ["treat_as_new", "dismiss"],
};

const DECISION_LABELS = {
  accept_candidate: "Accept this match",
  treat_as_new: "Treat as a new behavior",
  retire: "Retire the missing behavior",
  dismiss: "Dismiss",
} as const;

const short = (digest: string | null | undefined) => (digest ? digest.slice(0, 12) : "—");

function stepIds(steps: BehaviorStep[], into: string[] = []): string[] {
  for (const step of steps) {
    into.push(step.id);
    if (step.type === "decision") {
      stepIds(step.yes, into);
      stepIds(step.no, into);
    } else if (step.type === "loop") stepIds(step.body, into);
  }
  return into;
}

/** Steps of `behaviorId` that open reconciliation ambiguity touches (ambiguity markers). */
export function ambiguousStepIds(
  views: readonly ReconciliationView[],
  behaviorId: string,
  model: BehaviorModel | null,
): Set<string> {
  const ids = new Set<string>();
  for (const view of views) {
    for (const candidate of view.candidates) {
      if (candidate.status !== "ambiguous") continue;
      if (!candidate.persistent.some((side) => side.projectBehaviorId === behaviorId)) continue;
      if (candidate.stepMatches.length > 0) {
        for (const match of candidate.stepMatches) ids.add(match.persistentStepId);
      } else if (model) {
        for (const id of stepIds(model.body)) ids.add(id);
      }
    }
  }
  return ids;
}

export function HistoryPanel({
  history,
  onUndo,
}: {
  history: History;
  onUndo?: (transactionId: string) => void;
}) {
  const titleId = useId();
  return (
    <section aria-labelledby={titleId} className="program-editor__panel" data-panel="history">
      <h3 id={titleId}>History</h3>
      <p>
        {history.pointers.map((pointer, index) => (
          <span key={index} data-pointer={index === 0 ? "current" : "desired"}>
            {index === 0 ? "Current" : "Desired"}:{" "}
            {pointer ? `${short(pointer.revision)} (version ${pointer.version})` : "not set"}
            {index === 0 ? " · " : ""}
          </span>
        ))}
      </p>
      <h4>Revisions</h4>
      <ol className="program-editor__list">
        {history.revisions.map((revision) => (
          <li key={revision.behaviorRevision} data-revision={revision.behaviorRevision} data-origin={revision.origin}>
            <code>{short(revision.behaviorRevision)}</code> — {revision.origin}
            {revision.exceptional ? " (exceptional replacement)" : ""} by{" "}
            {revision.actor ? `${revision.actor.operatorId} via ${revision.actor.surface}` : "system"}
            {revision.parentRevisions.length > 0 && ` · parent ${revision.parentRevisions.map(short).join(", ")}`}
            {revision.evidenceRefs.length > 0 &&
              ` · evidence ${revision.evidenceRefs.filter((ref) => ref.availability === "available").length} available, ${revision.evidenceRefs.filter((ref) => ref.availability === "withdrawn").length} withdrawn`}
          </li>
        ))}
      </ol>
      <h4>Pointer moves</h4>
      <ol className="program-editor__list">
        {history.pointerMoves.map((move, index) => (
          <li key={index} data-pointer-move={move.reason}>
            {move.kind} → <code>{short(move.revision)}</code> ({move.reason})
          </li>
        ))}
      </ol>
      <h4>Transactions</h4>
      {history.transactions.length === 0 ? (
        <p className="quiet">No corrections yet.</p>
      ) : (
        <ol className="program-editor__list">
          {history.transactions.map(({ transaction, outcome }) => (
            <li key={transaction.transactionId} data-transaction-status={outcome.status}>
              <span className="program-editor__state" data-state={outcome.status}>
                {OUTCOME_LABELS[outcome.status]}
              </span>{" "}
              <code>{transaction.transactionId}</code> on {transaction.targetPointer} ·{" "}
              {transaction.commands.length} commands from {transaction.origin}
              {outcome.rejectionCode && ` · ${REJECTION_LABELS[outcome.rejectionCode] ?? outcome.rejectionCode}`}
              {transaction.rationale && <> · “{transaction.rationale}”</>}
              {outcome.status === "applied" && onUndo && (
                <button onClick={() => onUndo(transaction.transactionId)} type="button">
                  Undo (prepare inverse transaction)
                </button>
              )}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

export function DraftPanel({
  draft,
  outcome,
  rejection,
  onValidate,
  onCommit,
  onDiscard,
  onUndoLast,
}: {
  draft: DraftState;
  outcome: TransactionOutcome | null;
  rejection: string | null;
  onValidate?: () => void;
  onCommit?: () => void;
  onDiscard?: () => void;
  onUndoLast?: () => void;
}) {
  const titleId = useId();
  const canCommit = outcome?.status === "valid" && rejection === null;
  return (
    <section aria-labelledby={titleId} className="program-editor__panel" data-panel="draft">
      <h3 id={titleId}>Draft transaction on {draft.pointer}</h3>
      <p>
        Base revision <code>{short(draft.baseRevision)}</code> · {draft.commands.length} commands
        (not saved; a reload discards only this draft)
      </p>
      <ol className="program-editor__list">
        {draft.commands.map((command) => (
          <li key={command.commandId} data-command-type={command.type}>
            <code>{command.commandId}</code> {command.type.replace(/_/g, " ")}
          </li>
        ))}
      </ol>
      {outcome && (
        <div data-outcome={outcome.status} role="status">
          <p className="program-editor__state" data-state={outcome.status}>
            {OUTCOME_LABELS[outcome.status]}
            {outcome.resultingRevision && <> — resulting revision <code>{short(outcome.resultingRevision)}</code></>}
          </p>
          {outcome.diff && (
            <ul className="program-editor__list" aria-label="Semantic changes computed by the API">
              {outcome.diff.changes.map((change, index) => (
                <li key={index}>{change.summary}</li>
              ))}
            </ul>
          )}
        </div>
      )}
      {rejection && (
        <p className="program-editor__state" data-state="rejected" role="alert">
          {REJECTION_LABELS[rejection] ?? `Rejected: ${rejection}`}
        </p>
      )}
      <div className="section-actions">
        <button disabled={draft.commands.length === 0} onClick={onValidate} type="button">
          Validate with the API
        </button>
        <button disabled={!canCommit} onClick={onCommit} type="button">
          Commit
        </button>
        <button disabled={draft.commands.length === 0} onClick={onUndoLast} type="button">
          Remove last gesture
        </button>
        <button disabled={draft.commands.length === 0} onClick={onDiscard} type="button">
          Discard draft
        </button>
      </div>
    </section>
  );
}

export function ConflictPanel({
  onRebase,
  onDiscard,
}: {
  onRebase?: () => void;
  onDiscard?: () => void;
}) {
  return (
    <section className="program-editor__panel" data-panel="conflict" role="alert">
      <h3>
        <span className="program-editor__state" data-state="conflict">Conflict</span>: the pointer moved
      </h3>
      <p>
        Someone changed this behavior after your draft started. Nothing was applied and nothing
        is merged automatically. Reload the latest revision and re-validate your gestures
        against it, or discard the draft.
      </p>
      <div className="section-actions">
        <button onClick={onRebase} type="button">Reload latest and re-validate draft</button>
        <button onClick={onDiscard} type="button">Discard draft</button>
      </div>
    </section>
  );
}

function coverageState(comparison: SemanticComparison): "partial" | "complete" | "unrecorded" {
  if (comparison.coverage) return comparison.coverage.partial ? "partial" : "complete";
  return comparison.coverageDigest ? "partial" : "unrecorded";
}

function coverageLabel(comparison: SemanticComparison): string {
  const coverage = comparison.coverage;
  if (coverage) {
    const counts = `${coverage.collectedPaths} of ${coverage.requestedPaths} paths`;
    return coverage.partial ? `coverage partial (${counts})` : `coverage complete (${counts})`;
  }
  // Without a summary nothing proves completeness, so the view never implies it.
  return comparison.coverageDigest
    ? "coverage recorded; summary unavailable (treat as partial)"
    : "coverage not recorded (treat as partial)";
}

export function ComparisonView({ comparison }: { comparison: SemanticComparison }) {
  const titleId = useId();
  const kindLabel = {
    source_vs_current: "Reviewed source against accepted current",
    current_vs_desired: "Accepted current against approved desired",
    source_vs_desired: "Reviewed source against approved desired",
  }[comparison.kind];
  return (
    <section aria-labelledby={titleId} className="program-editor__panel" data-panel="comparison" data-comparison-kind={comparison.kind}>
      <h3 id={titleId}>{kindLabel}</h3>
      <p>
        <code>{short(comparison.leftRevision)}</code> → <code>{short(comparison.rightRevision)}</code> ·{" "}
        <span className="program-editor__state" data-state={comparison.diff.status}>
          {comparison.diff.status.replace(/_/g, " ")}
        </span>
        {comparison.ambiguityCandidateIds.length > 0 &&
          ` · ${comparison.ambiguityCandidateIds.length} unresolved ambiguity (not conformance)`}
        {" · "}
        <span
          className="program-editor__state"
          data-coverage={coverageState(comparison)}
        >
          {coverageLabel(comparison)}
        </span>
      </p>
      {comparison.diff.changes.length === 0 ? (
        <p>No semantic differences.</p>
      ) : (
        <ul className="program-editor__list">
          {comparison.diff.changes.map((change, index) => (
            <li key={index} data-change-type={change.type}>{change.summary}</li>
          ))}
        </ul>
      )}
    </section>
  );
}

function ResolutionForm({
  candidate,
  onResolve,
}: {
  candidate: Candidate;
  onResolve: (decision: (typeof ALLOWED_DECISIONS)[Candidate["kind"]][number], rationale: string) => void;
}) {
  const decisions = ALLOWED_DECISIONS[candidate.kind];
  const [decision, setDecision] = useState(decisions[0]);
  const [rationale, setRationale] = useState("");
  const selectId = useId();
  const rationaleId = useId();
  if (!decision) return null;
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        onResolve(decision, rationale.trim());
      }}
    >
      <label htmlFor={selectId}>Decision</label>
      <select id={selectId} onChange={(event) => setDecision(event.target.value as typeof decision)} value={decision}>
        {decisions.map((option) => (
          <option key={option} value={option}>{DECISION_LABELS[option]}</option>
        ))}
      </select>
      <label htmlFor={rationaleId}>Rationale</label>
      <input id={rationaleId} onChange={(event) => setRationale(event.target.value)} value={rationale} />
      <button type="submit">Record decision</button>
    </form>
  );
}

export function ReconciliationPanel({
  views,
  onResolve,
}: {
  views: readonly ReconciliationView[];
  onResolve?: (
    view: ReconciliationView,
    candidate: Candidate,
    decision: "accept_candidate" | "treat_as_new" | "retire" | "dismiss",
    rationale: string,
  ) => void;
}) {
  const titleId = useId();
  return (
    <section aria-labelledby={titleId} className="program-editor__panel" data-panel="reconciliation">
      <h3 id={titleId}>Reconciliation</h3>
      {views.length === 0 && <p className="quiet">No reconciliation recorded.</p>}
      {views.map((view) => (
        <div key={view.reconciliation.reconciliationId} data-reconciliation={view.reconciliation.reconciliationId}>
          <h4>
            Review <code>{short(view.reconciliation.comparisonContentSha)}</code>
            {view.reconciliation.runId === null && " (run deleted)"}
          </h4>
          <ul className="program-editor__list">
            {view.candidates.map((candidate) => (
              <li key={candidate.candidateId} data-candidate-kind={candidate.kind} data-candidate-status={candidate.status}>
                <strong>{candidate.kind}</strong> —{" "}
                <span className="program-editor__state" data-state={candidate.status}>
                  {CANDIDATE_STATUS_LABELS[candidate.status]}
                </span>{" "}
                · confidence {candidate.confidence}/100 · {candidate.rationaleCodes.join(", ")}
                {candidate.advisory && <span data-advisory="true"> · Advisory (model-proposed; cannot resolve itself)</span>}
                {candidate.status === "ambiguous" && onResolve && ALLOWED_DECISIONS[candidate.kind].length > 0 && (
                  <ResolutionForm
                    candidate={candidate}
                    onResolve={(decision, rationale) => onResolve(view, candidate, decision, rationale)}
                  />
                )}
              </li>
            ))}
          </ul>
        </div>
      ))}
    </section>
  );
}

export function PublicationPanel({
  plan,
  records,
}: {
  plan: PublicationPlan | null;
  records: readonly PublicationRecord[];
}) {
  const titleId = useId();
  return (
    <section aria-labelledby={titleId} className="program-editor__panel" data-panel="publication">
      <h3 id={titleId}>Publication</h3>
      {plan && (
        <div data-plan-digest={plan.planDigest}>
          <h4>Preview (nothing posted)</h4>
          {plan.refusal && (
            <p className="program-editor__state" data-state="refused">Refused: {plan.refusal}</p>
          )}
          <ul className="program-editor__list">
            {plan.artifacts.map((artifact) => (
              <li key={artifact.idempotencyKey} data-artifact={artifact.artifactKind}>
                {artifact.payload.title} · {CONCLUSION_LABELS[artifact.payload.conclusion]} · digest{" "}
                <code>{short(artifact.payloadDigest)}</code>
                {artifact.payload.truncated && " · truncated to the provider limit"}
                <pre className="program-editor__payload">{artifact.payload.summary}</pre>
              </li>
            ))}
          </ul>
        </div>
      )}
      <h4>Records</h4>
      {records.length === 0 ? (
        <p className="quiet">Nothing published.</p>
      ) : (
        <ul className="program-editor__list">
          {records.map((record) => (
            <li key={record.idempotencyKey} data-publication-state={record.state}>
              PR #{record.target.pullRequest} · {record.artifactKind.replace(/_/g, " ")} ·{" "}
              <span className="program-editor__state" data-state={record.state}>
                {PUBLICATION_STATE_LABELS[record.state]}
              </span>
              {record.refusal && ` (${record.refusal})`} · {CONCLUSION_LABELS[record.conclusion]}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
