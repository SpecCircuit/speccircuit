import type {
  BehaviorStep,
  CheckStatus,
  ClaimSupportStatus,
  GateStatus,
  SequenceRef,
  VerificationOverlay,
  VerificationTargetMarker,
} from "../api/schemas";
import type { LayoutSequenceAnchor } from "./behaviorDiagramLayout";

/**
 * Pure helpers that map exact verification records onto diagram badges. Every distinct
 * check, claim-support, and gate state keeps its own label and modifier; nothing here
 * aggregates states, infers coverage, or touches canonical behavior data.
 */

export type VerificationState =
  | `check:${CheckStatus}`
  | `claim:${ClaimSupportStatus}`
  | `gate:${GateStatus}`
  | "evidence:missing"
  | "evidence:truncated";

export const CHECK_STATE_LABELS: Record<CheckStatus, string> = {
  queued: "Check queued",
  running: "Check running",
  passed: "Check passed",
  failed: "Check failed",
  unsupported: "Check unsupported",
  incomplete: "Check incomplete",
  infrastructure_error: "Infrastructure error",
  policy_denied: "Policy denied",
  cancelled: "Check cancelled",
};

export const CLAIM_STATE_LABELS: Record<ClaimSupportStatus, string> = {
  supported: "Claim supported by evidence",
  contradicted: "Claim contradicted by evidence",
  inconclusive: "Claim inconclusive",
};

export const GATE_STATE_LABELS: Record<GateStatus, string> = {
  requirements_satisfied: "Protected requirements satisfied (not acceptance)",
  blocked: "Protected gate blocked",
  inconclusive: "Protected gate inconclusive",
  policy_denied: "Protected gate policy denied",
};

export const EVIDENCE_FLAG_LABELS = {
  "evidence:missing": "Evidence missing",
  "evidence:truncated": "Evidence truncated",
} as const;

export function stateLabel(state: VerificationState): string {
  if (state.startsWith("check:")) return CHECK_STATE_LABELS[state.slice(6) as CheckStatus];
  if (state.startsWith("claim:")) return CLAIM_STATE_LABELS[state.slice(6) as ClaimSupportStatus];
  if (state.startsWith("gate:")) return GATE_STATE_LABELS[state.slice(5) as GateStatus];
  return EVIDENCE_FLAG_LABELS[state as keyof typeof EVIDENCE_FLAG_LABELS];
}

/** CSS modifier for one state: `check-failed`, `claim-supported`, `evidence-missing`, ... */
export function stateModifier(state: VerificationState): string {
  return state.replace(":", "-");
}

export function markerStates(marker: VerificationTargetMarker): VerificationState[] {
  const states = new Set<VerificationState>();
  for (const item of marker.evidence) {
    states.add(`check:${item.status}`);
    if (item.missing) states.add("evidence:missing");
    if (item.truncated) states.add("evidence:truncated");
  }
  for (const item of marker.assessments) states.add(`claim:${item.status}`);
  return [...states].sort();
}

export interface VerificationIndex {
  behaviorRevision: string;
  byStep: Map<string, VerificationTargetMarker>;
  byBranch: Map<string, VerificationTargetMarker>;
  behavior: VerificationTargetMarker | null;
  general: VerificationTargetMarker | null;
}

export function branchKey(decisionId: string, branch: "yes" | "no"): string {
  return `${decisionId}:${branch}`;
}

export function indexVerificationOverlay(overlay: VerificationOverlay): VerificationIndex {
  const index: VerificationIndex = {
    behaviorRevision: overlay.behaviorRevision,
    byStep: new Map(),
    byBranch: new Map(),
    behavior: null,
    general: null,
  };
  for (const marker of overlay.markers) {
    const target = marker.target;
    if (target.kind === "behavior") index.behavior = marker;
    else if (target.kind === "general") index.general = marker;
    else if (target.kind === "decision_branch" && target.stepId && target.branch) {
      index.byBranch.set(branchKey(target.stepId, target.branch), marker);
    } else if (target.stepId) index.byStep.set(target.stepId, marker);
  }
  return index;
}

/** An overlay only applies to the exact revision it was derived from. */
export function overlayAppliesTo(
  overlay: VerificationOverlay | null | undefined,
  model: { id: string; revision: string },
): overlay is VerificationOverlay {
  return Boolean(
    overlay && overlay.behaviorId === model.id && overlay.behaviorRevision === model.revision,
  );
}

/**
 * The future-editor seam, as pure data: a hypothetical insertion at a layout anchor maps
 * to exactly the shape `InsertStepCommand` takes. No renderer code calls this and no
 * gesture exists; it only proves the addressing is already command-compatible.
 */
export interface InsertStepCommandShape {
  type: "insert_step";
  commandId: string;
  sequence: SequenceRef;
  index: number;
  step: Omit<BehaviorStep, "id"> & { key?: string };
}

export function insertionCommandForAnchor(
  anchor: Pick<LayoutSequenceAnchor, "sequence" | "index">,
  step: Omit<BehaviorStep, "id">,
  commandId: string,
): InsertStepCommandShape {
  return { type: "insert_step", commandId, sequence: anchor.sequence, index: anchor.index, step };
}
