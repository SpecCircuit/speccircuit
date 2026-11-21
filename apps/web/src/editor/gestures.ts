import type { BehaviorModel, BehaviorStep, SequenceRef } from "../api/schemas";
import type { BehaviorCommand, BehaviorPatch, DraftStep, StepPatch } from "./commands";

/**
 * Pure DRAKON gesture builders: `(model, gesture, commandId) → BehaviorCommand[]`.
 *
 * A gesture is what a reviewer did in the diagram, addressed semantically: an anchor is a
 * `sequence` + `index` (the same addressing `insertionCommandForAnchor` proved), a step is
 * its ID. Builders never apply commands, compute revisions, or derive diffs; the API
 * validates every draft and returns the resulting revision and semantic diff.
 */

export interface Anchor {
  sequence: SequenceRef;
  index: number;
}

export type Gesture =
  | { kind: "insertStep"; target: { anchor: Anchor }; input: DraftStep }
  | { kind: "editStep"; target: { stepId: string }; input: StepPatch }
  | { kind: "removeStep"; target: { stepId: string }; input?: Record<string, never> }
  | { kind: "moveStep"; target: { stepId: string; anchor: Anchor }; input?: Record<string, never> }
  | {
      kind: "replaceDecisionBranch";
      target: { decisionId: string; branch: "yes" | "no" };
      input: { steps: DraftStep[] };
    }
  | { kind: "editBehavior"; target: Record<string, never>; input: BehaviorPatch };

export class GestureError extends Error {
  constructor(readonly code: string, message: string) {
    super(message);
    this.name = "GestureError";
  }
}

interface Location {
  step: BehaviorStep;
  sequence: SequenceRef;
  index: number;
}

function children(step: BehaviorStep): [SequenceRef, BehaviorStep[]][] {
  if (step.type === "decision") {
    return [
      [{ kind: "decision_yes", decisionId: step.id }, step.yes],
      [{ kind: "decision_no", decisionId: step.id }, step.no],
    ];
  }
  if (step.type === "loop") return [[{ kind: "loop_body", loopId: step.id }, step.body]];
  return [];
}

export function locateStep(model: BehaviorModel, stepId: string): Location | null {
  const visit = (steps: BehaviorStep[], sequence: SequenceRef): Location | null => {
    for (let index = 0; index < steps.length; index += 1) {
      const step = steps[index];
      if (step.id === stepId) return { step, sequence, index };
      for (const [childSequence, childSteps] of children(step)) {
        const found = visit(childSteps, childSequence);
        if (found) return found;
      }
    }
    return null;
  };
  return visit(model.body, { kind: "behavior_body" });
}

export function resolveSequence(model: BehaviorModel, sequence: SequenceRef): BehaviorStep[] | null {
  if (sequence.kind === "behavior_body") return model.body;
  const ownerId = sequence.kind === "loop_body" ? sequence.loopId : sequence.decisionId;
  const owner = locateStep(model, ownerId)?.step;
  if (!owner) return null;
  if (sequence.kind === "loop_body") return owner.type === "loop" ? owner.body : null;
  if (owner.type !== "decision") return null;
  return sequence.kind === "decision_yes" ? owner.yes : owner.no;
}

function sameSequence(left: SequenceRef, right: SequenceRef): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}

function contains(step: BehaviorStep, stepId: string): boolean {
  return children(step).some(([, steps]) =>
    steps.some((child) => child.id === stepId || contains(child, stepId)),
  );
}

function sequenceOwner(sequence: SequenceRef): string | null {
  if (sequence.kind === "behavior_body") return null;
  return sequence.kind === "loop_body" ? sequence.loopId : sequence.decisionId;
}

function requireAnchor(model: BehaviorModel, anchor: Anchor): BehaviorStep[] {
  const steps = resolveSequence(model, anchor.sequence);
  if (!steps) throw new GestureError("unknown_target", "anchor sequence is not in this behavior");
  if (!Number.isInteger(anchor.index) || anchor.index < 0 || anchor.index > steps.length) {
    throw new GestureError("index_out_of_range", "anchor index is outside its sequence");
  }
  return steps;
}

function requireStep(model: BehaviorModel, stepId: string): Location {
  const location = locateStep(model, stepId);
  if (!location) throw new GestureError("unknown_target", "step is not in this behavior");
  return location;
}

export function buildGesture(
  model: BehaviorModel,
  gesture: Gesture,
  commandId: string,
): BehaviorCommand[] {
  switch (gesture.kind) {
    case "insertStep": {
      requireAnchor(model, gesture.target.anchor);
      return [
        {
          type: "insert_step",
          commandId,
          sequence: gesture.target.anchor.sequence,
          index: gesture.target.anchor.index,
          step: gesture.input,
        },
      ];
    }
    case "editStep": {
      const { step } = requireStep(model, gesture.target.stepId);
      if (step.type !== gesture.input.stepType) {
        throw new GestureError("step_type_mismatch", "patch type does not match the step");
      }
      if (Object.keys(gesture.input).length < 2) {
        throw new GestureError("empty_patch", "an edit must change at least one field");
      }
      return [{ type: "update_step", commandId, stepId: step.id, patch: gesture.input }];
    }
    case "removeStep": {
      const { step } = requireStep(model, gesture.target.stepId);
      return [{ type: "remove_step", commandId, stepId: step.id }];
    }
    case "moveStep": {
      const location = requireStep(model, gesture.target.stepId);
      const anchor = gesture.target.anchor;
      requireAnchor(model, anchor);
      const owner = sequenceOwner(anchor.sequence);
      if (owner === location.step.id || (owner !== null && contains(location.step, owner))) {
        throw new GestureError("cycle", "a step cannot move into its own subtree");
      }
      // Anchors index the sequence as drawn; the server reads a same-sequence target index
      // after the moved step is removed, so a later anchor shifts down by one.
      let targetIndex = anchor.index;
      if (sameSequence(location.sequence, anchor.sequence) && location.index < anchor.index) {
        targetIndex -= 1;
      }
      if (sameSequence(location.sequence, anchor.sequence) && targetIndex === location.index) {
        throw new GestureError("no_change", "the step is already at this position");
      }
      return [
        {
          type: "move_step",
          commandId,
          stepId: location.step.id,
          targetSequence: anchor.sequence,
          targetIndex,
        },
      ];
    }
    case "replaceDecisionBranch": {
      const { step } = requireStep(model, gesture.target.decisionId);
      if (step.type !== "decision") {
        throw new GestureError("step_type_mismatch", "only a decision has branches");
      }
      return [
        {
          type: "replace_decision_branch",
          commandId,
          decisionId: step.id,
          branch: gesture.target.branch,
          steps: gesture.input.steps,
        },
      ];
    }
    case "editBehavior": {
      if (Object.keys(gesture.input).length === 0) {
        throw new GestureError("empty_patch", "an edit must change at least one field");
      }
      return [{ type: "update_behavior", commandId, patch: gesture.input }];
    }
  }
}

/** Builds every gesture in order with deterministic `gesture-<n>` command IDs. */
export function buildGestures(
  model: BehaviorModel,
  gestures: readonly Gesture[],
  firstNumber = 1,
): BehaviorCommand[] {
  return gestures.flatMap((gesture, offset) =>
    buildGesture(model, gesture, `gesture-${firstNumber + offset}`),
  );
}
