import { useId, useState, type KeyboardEvent } from "react";
import type { BehaviorModel, BehaviorStep } from "../../api/schemas";
import type { DraftStep, StepPatch } from "../../editor/commands";
import { sequenceLabel } from "../../editor/commands";
import { locateStep, type Anchor, type Gesture } from "../../editor/gestures";

/**
 * Keyboard-accessible controls that turn a diagram target (anchor or step) plus form input
 * into a typed gesture. They emit gestures only; the draft reducer builds commands and the
 * API validates them. Escape cancels the pending target.
 */

type StepKind = BehaviorStep["type"];

export function draftStepFor(kind: StepKind, label: string, nested: string): DraftStep {
  switch (kind) {
    case "action":
      return { type: "action", title: label };
    case "call":
      return { type: "call", title: label };
    case "outcome":
      return { type: "outcome", title: label };
    case "decision":
      return { type: "decision", question: label, yes: [{ type: "action", title: nested || "Continue" }], no: [] };
    case "loop":
      return { type: "loop", title: label, body: [{ type: "action", title: nested || "Repeat step" }] };
  }
}

function InsertForm({ anchor, onGesture }: { anchor: Anchor; onGesture: (gesture: Gesture) => void }) {
  const [kind, setKind] = useState<StepKind>("action");
  const [label, setLabel] = useState("");
  const [nested, setNested] = useState("");
  const kindId = useId();
  const labelId = useId();
  const nestedId = useId();
  return (
    <form
      aria-label="Insert a step"
      onSubmit={(event) => {
        event.preventDefault();
        if (!label.trim()) return;
        onGesture({ kind: "insertStep", target: { anchor }, input: draftStepFor(kind, label.trim(), nested.trim()) });
      }}
    >
      <p>
        Insert into the {sequenceLabel(anchor.sequence)} at position {anchor.index + 1}
      </p>
      <label htmlFor={kindId}>Step kind</label>
      <select id={kindId} onChange={(event) => setKind(event.target.value as StepKind)} value={kind}>
        <option value="action">Action</option>
        <option value="call">Call</option>
        <option value="outcome">Outcome</option>
        <option value="decision">Decision</option>
        <option value="loop">Loop</option>
      </select>
      <label htmlFor={labelId}>{kind === "decision" ? "Question" : "Title"}</label>
      <input id={labelId} onChange={(event) => setLabel(event.target.value)} required value={label} />
      {(kind === "decision" || kind === "loop") && (
        <>
          <label htmlFor={nestedId}>{kind === "decision" ? "First step on the yes branch" : "First step in the loop"}</label>
          <input id={nestedId} onChange={(event) => setNested(event.target.value)} value={nested} />
        </>
      )}
      <button type="submit">Add to draft</button>
    </form>
  );
}

function StepForm({
  step,
  onGesture,
  onStartMove,
}: {
  step: BehaviorStep;
  onGesture: (gesture: Gesture) => void;
  onStartMove: (stepId: string) => void;
}) {
  const current = step.type === "decision" ? step.question : step.title;
  const [label, setLabel] = useState(current);
  const [condition, setCondition] = useState(step.type === "loop" ? step.condition ?? "" : "");
  const [branch, setBranch] = useState<"yes" | "no">("yes");
  const [branchTitle, setBranchTitle] = useState("");
  const labelId = useId();
  const conditionId = useId();
  const branchId = useId();
  const branchTitleId = useId();
  return (
    <div aria-label={`Edit step ${step.id}`} role="group">
      <form
        onSubmit={(event) => {
          event.preventDefault();
          const value = label.trim();
          if (!value || value === current) return;
          const patch: StepPatch =
            step.type === "decision"
              ? { stepType: "decision", question: value }
              : ({ stepType: step.type, title: value } as StepPatch);
          onGesture({ kind: "editStep", target: { stepId: step.id }, input: patch });
        }}
      >
        <label htmlFor={labelId}>{step.type === "decision" ? "Condition (question)" : "Title"}</label>
        <input id={labelId} onChange={(event) => setLabel(event.target.value)} value={label} />
        <button type="submit">Change</button>
      </form>
      {step.type === "loop" && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            onGesture({
              kind: "editStep",
              target: { stepId: step.id },
              input: { stepType: "loop", condition: condition.trim() || null },
            });
          }}
        >
          <label htmlFor={conditionId}>Loop condition</label>
          <input id={conditionId} onChange={(event) => setCondition(event.target.value)} value={condition} />
          <button type="submit">Change condition</button>
        </form>
      )}
      {step.type === "decision" && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            const title = branchTitle.trim();
            onGesture({
              kind: "replaceDecisionBranch",
              target: { decisionId: step.id, branch },
              input: { steps: title ? [{ type: "action", title }] : [] },
            });
          }}
        >
          <label htmlFor={branchId}>Replace branch</label>
          <select id={branchId} onChange={(event) => setBranch(event.target.value as "yes" | "no")} value={branch}>
            <option value="yes">Yes</option>
            <option value="no">No</option>
          </select>
          <label htmlFor={branchTitleId}>With one action (empty clears the branch)</label>
          <input id={branchTitleId} onChange={(event) => setBranchTitle(event.target.value)} value={branchTitle} />
          <button type="submit">Replace branch</button>
        </form>
      )}
      <div className="section-actions">
        <button onClick={() => onStartMove(step.id)} type="button">Move… (then choose an insertion point)</button>
        <button onClick={() => onGesture({ kind: "removeStep", target: { stepId: step.id } })} type="button">
          Remove step
        </button>
      </div>
    </div>
  );
}

function BehaviorForm({ model, onGesture }: { model: BehaviorModel; onGesture: (gesture: Gesture) => void }) {
  const [title, setTitle] = useState(model.title);
  const [description, setDescription] = useState(model.description ?? "");
  const titleId = useId();
  const descriptionId = useId();
  return (
    <form
      aria-label="Edit behavior fields"
      onSubmit={(event) => {
        event.preventDefault();
        const patch: { title?: string; description?: string | null } = {};
        if (title.trim() && title.trim() !== model.title) patch.title = title.trim();
        const nextDescription = description.trim() || null;
        if (nextDescription !== model.description) patch.description = nextDescription;
        if (Object.keys(patch).length > 0) onGesture({ kind: "editBehavior", target: {}, input: patch });
      }}
    >
      <label htmlFor={titleId}>Behavior title</label>
      <input id={titleId} onChange={(event) => setTitle(event.target.value)} value={title} />
      <label htmlFor={descriptionId}>Description</label>
      <input id={descriptionId} onChange={(event) => setDescription(event.target.value)} value={description} />
      <button type="submit">Change behavior fields</button>
    </form>
  );
}

export function GestureControls({
  model,
  selectedStepId,
  pendingAnchor,
  moveSourceId,
  onGesture,
  onStartMove,
  onCancel,
}: {
  model: BehaviorModel;
  selectedStepId: string | null;
  pendingAnchor: Anchor | null;
  moveSourceId: string | null;
  onGesture: (gesture: Gesture) => void;
  onStartMove: (stepId: string) => void;
  onCancel: () => void;
}) {
  const step = selectedStepId ? locateStep(model, selectedStepId)?.step ?? null : null;
  const handleKey = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key === "Escape") onCancel();
  };
  return (
    <section aria-label="Gesture controls" className="program-editor__panel" data-panel="gestures" onKeyDown={handleKey}>
      <h3>Edit</h3>
      {moveSourceId && !pendingAnchor && (
        <p role="status">
          Moving <code>{moveSourceId}</code>: choose an insertion point in the diagram, or press Escape.
        </p>
      )}
      {moveSourceId && pendingAnchor && (
        <div role="group" aria-label="Confirm move">
          <p>
            Move <code>{moveSourceId}</code> into the {sequenceLabel(pendingAnchor.sequence)} at position{" "}
            {pendingAnchor.index + 1}?
          </p>
          <button
            onClick={() =>
              onGesture({ kind: "moveStep", target: { stepId: moveSourceId, anchor: pendingAnchor } })
            }
            type="button"
          >
            Move here
          </button>
          <button onClick={onCancel} type="button">Cancel</button>
        </div>
      )}
      {!moveSourceId && pendingAnchor && <InsertForm anchor={pendingAnchor} onGesture={onGesture} />}
      {!pendingAnchor && !moveSourceId && step && (
        <StepForm key={step.id} onGesture={onGesture} onStartMove={onStartMove} step={step} />
      )}
      {!pendingAnchor && !moveSourceId && !step && (
        <p className="quiet">Select a step or an insertion point in the diagram.</p>
      )}
      <BehaviorForm model={model} onGesture={onGesture} />
    </section>
  );
}
