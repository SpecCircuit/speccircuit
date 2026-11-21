import type { BehaviorModel } from "../api/schemas";
import type { BehaviorCommand, PointerKind, TransactionSubmission } from "./commands";
import { buildGesture, type Gesture } from "./gestures";

/**
 * The only client-side behavior state: an uncommitted list of commands against one exact
 * base revision of one pointer. It is a pure reducer — it never applies commands or derives
 * a revision; a reload loses only this draft. The API validates it (`transactions:validate`)
 * and commits it (`transactions`).
 */
export interface DraftState {
  pointer: PointerKind;
  baseRevision: string;
  gestures: Gesture[];
  commands: BehaviorCommand[];
  nextNumber: number;
}

export type DraftAction =
  | { type: "add"; model: BehaviorModel; gesture: Gesture }
  | { type: "undoLast" }
  | { type: "start"; pointer: PointerKind; baseRevision: string }
  | { type: "discard" }
  | { type: "rebase"; model: BehaviorModel; baseRevision: string };

export function emptyDraft(pointer: PointerKind, baseRevision: string): DraftState {
  return { pointer, baseRevision, gestures: [], commands: [], nextNumber: 1 };
}

function rebuild(model: BehaviorModel, state: DraftState, gestures: Gesture[]): DraftState {
  let number = 1;
  const commands = gestures.flatMap((gesture) => buildGesture(model, gesture, `gesture-${number++}`));
  return { ...state, gestures, commands, nextNumber: number };
}

export function draftReducer(state: DraftState, action: DraftAction): DraftState {
  switch (action.type) {
    case "add": {
      const commands = buildGesture(action.model, action.gesture, `gesture-${state.nextNumber}`);
      return {
        ...state,
        gestures: [...state.gestures, action.gesture],
        commands: [...state.commands, ...commands],
        nextNumber: state.nextNumber + 1,
      };
    }
    case "undoLast": {
      if (state.gestures.length === 0) return state;
      // Every gesture builds exactly one command.
      return {
        ...state,
        gestures: state.gestures.slice(0, -1),
        commands: state.commands.slice(0, -1),
        nextNumber: state.nextNumber - 1,
      };
    }
    case "start":
      return emptyDraft(action.pointer, action.baseRevision);
    case "discard":
      return emptyDraft(state.pointer, state.baseRevision);
    case "rebase":
      // Never an automatic merge: the same gestures are rebuilt against the newer revision
      // and must pass fresh API validation before anything can be committed.
      return rebuild(action.model, { ...state, baseRevision: action.baseRevision }, state.gestures);
  }
}

export function draftSubmission(
  state: DraftState,
  transactionId: string,
  rationale?: string,
): TransactionSubmission {
  return {
    transactionId,
    baseRevision: state.baseRevision,
    targetPointer: state.pointer,
    commands: state.commands,
    ...(rationale ? { rationale } : {}),
  };
}
