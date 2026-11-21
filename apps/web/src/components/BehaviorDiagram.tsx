import { useId, useState, type ReactNode } from "react";
import type {
  BehaviorModel,
  BehaviorStep,
  SemanticDiff,
  SourceRef,
  VerificationOverlay,
  VerificationTargetMarker,
} from "../api/schemas";
import { DIAGRAM_THEME, type DiagramTheme } from "../config";
import {
  compileBehaviorDiagramLayout,
  scaledDiagramDimensions,
  type LayoutNode,
  type LayoutSegment,
  type LayoutSequenceAnchor,
} from "./behaviorDiagramLayout";
import { VerificationBadges } from "./VerificationBadges";
import { VerificationInspector } from "./VerificationInspector";
import {
  branchKey,
  indexVerificationOverlay,
  markerStates,
  overlayAppliesTo,
  type VerificationIndex,
} from "./verificationOverlay";

export { VerificationBadges } from "./VerificationBadges";

export type DiagramMode = "before" | "changes" | "after";

/**
 * The base renderer draws one canonical `BehaviorModel` on its own. Every other input is
 * an optional overlay layered on top: the semantic-diff overlay (before/after/diff/mode),
 * the verification overlay (exact records keyed by target), and controlled selection.
 * Overlays never mutate the model; they only add attributes, badges, and inspector rows.
 */
/**
 * Edit-mode overlay. When present, sequence anchors become focusable insertion
 * controls and steps marked ambiguous by reconciliation carry a visible text marker. The
 * renderer still owns no behavior state: an anchor activation only reports the semantic
 * `sequence` + `index` address; gesture builders turn it into commands.
 */
export interface DiagramEditor {
  /** Present only in edit mode; without it anchors stay inert. */
  onAnchor?: (anchor: { sequence: LayoutSequenceAnchor["sequence"]; index: number }) => void;
  activeAnchorId?: string;
  ambiguousStepIds?: ReadonlySet<string>;
}

export interface StandaloneDiagramProps {
  model: BehaviorModel;
  editor?: DiagramEditor;
  side?: DiagramSide;
  diff?: SemanticDiff | null;
  verification?: VerificationOverlay | null;
  selectedStepId?: string;
  onSelectStep?: (stepId: string) => void;
  theme?: DiagramTheme;
}

export interface ComparisonDiagramProps {
  model?: undefined;
  before: BehaviorModel | null;
  after: BehaviorModel | null;
  diff: SemanticDiff;
  mode: DiagramMode;
  verification?: VerificationOverlay | null;
  selectedStepId?: string;
  onSelectStep?: (stepId: string) => void;
  theme?: DiagramTheme;
}

export type BehaviorDiagramProps = StandaloneDiagramProps | ComparisonDiagramProps;

export type DiagramSide = "before" | "after";
type NodeStatus = "added" | "removed" | "changed" | "moved";
type ZoomLevel = 75 | 100 | 125;

const STATUS_ORDER: NodeStatus[] = ["added", "removed", "changed", "moved"];
const ZOOM_LEVELS: ZoomLevel[] = [75, 100, 125];
const NODE_KIND_LABELS: Record<BehaviorStep["type"], string> = {
  action: "Action",
  decision: "Decision",
  loop: "Loop",
  call: "Call",
  outcome: "Outcome",
};

interface StatusIndex {
  added: Set<string>;
  removed: Set<string>;
  changed: Set<string>;
  moved: Set<string>;
}

function statusIndex(diff: SemanticDiff | null | undefined): StatusIndex {
  const result: StatusIndex = {
    added: new Set(),
    removed: new Set(),
    changed: new Set(),
    moved: new Set(),
  };
  if (!diff) return result;
  for (const change of diff.changes) {
    if (!("stepId" in change)) continue;
    if (change.type === "step_added") result.added.add(change.stepId);
    else if (change.type === "step_removed") result.removed.add(change.stepId);
    else if (change.type === "step_changed") result.changed.add(change.stepId);
    else if (change.type === "step_moved") result.moved.add(change.stepId);
  }
  return result;
}

const NON_SEMANTIC_STEP_FIELDS = new Set([
  "id",
  "sourceRefs",
  "confidence",
  "yes",
  "no",
  "body",
]);

/** Mirror of the backend's canonical semantic projection, minus child sequences. */
function semanticKey(step: BehaviorStep): string {
  const entries = Object.entries(step as unknown as Record<string, unknown>)
    .filter(([key]) => !NON_SEMANTIC_STEP_FIELDS.has(key))
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  return JSON.stringify(entries);
}

function semanticKeys(model: BehaviorModel | null): Set<string> {
  const result = new Set<string>();
  if (!model) return result;
  for (const step of collectSteps(model.body).values()) result.add(semanticKey(step));
  return result;
}

function statusesForStep(
  step: BehaviorStep,
  side: DiagramSide,
  statuses: StatusIndex,
  allStatus?: "added" | "removed",
  counterpartKeys?: Set<string>,
): NodeStatus[] {
  if (allStatus) return [allStatus];
  // A replaced behavior regenerates every step ID, so an untouched step arrives as a
  // removal beside an addition. Identical semantics on the far side means unchanged.
  const echoed = counterpartKeys?.has(semanticKey(step)) ?? false;
  const stepId = step.id;
  return STATUS_ORDER.filter((status) => {
    if (status === "added") return side === "after" && !echoed && statuses.added.has(stepId);
    if (status === "removed") return side === "before" && !echoed && statuses.removed.has(stepId);
    return statuses[status].has(stepId);
  });
}

function collectSteps(
  steps: BehaviorStep[],
  result = new Map<string, BehaviorStep>(),
): Map<string, BehaviorStep> {
  for (const step of steps) {
    result.set(step.id, step);
    if (step.type === "decision") collectSteps([...step.yes, ...step.no], result);
    else if (step.type === "loop") collectSteps(step.body, result);
  }
  return result;
}

function statusText(statuses: NodeStatus[]): string {
  return statuses.map((status) => status[0].toUpperCase() + status.slice(1)).join(", ");
}

function segmentStyle(segment: LayoutSegment) {
  const horizontal = segment.y1 === segment.y2;
  return {
    left: Math.min(segment.x1, segment.x2),
    top: Math.min(segment.y1, segment.y2),
    width: horizontal ? Math.max(1, Math.abs(segment.x2 - segment.x1)) : 2,
    height: horizontal ? 2 : Math.max(1, Math.abs(segment.y2 - segment.y1)),
  };
}

function segmentDirection(segment: LayoutSegment): "down" | "left" | "right" | "up" {
  if (segment.x1 === segment.x2) return segment.y2 >= segment.y1 ? "down" : "up";
  return segment.x2 >= segment.x1 ? "right" : "left";
}

function sourceLocation(sourceRef: SourceRef): string {
  const lines = sourceRef.startLine === null
    ? ""
    : `:${sourceRef.startLine}${sourceRef.endLine === null || sourceRef.endLine === sourceRef.startLine ? "" : `-${sourceRef.endLine}`}`;
  return `${sourceRef.repoRelativePath}${lines} @ ${sourceRef.revision}`;
}

function DetailList({ items, empty }: { items: string[]; empty: string }) {
  return items.length > 0
    ? <ul>{items.map((item) => <li key={item}>{item}</li>)}</ul>
    : <span className="quiet">{empty}</span>;
}

function StepInspector({ step }: { step: BehaviorStep | undefined }) {
  if (!step) return <p className="quiet">Select a step to inspect its details.</p>;
  const fullLabel = step.type === "decision" ? step.question : step.title;
  return (
    <>
      <h4>Step details</h4>
      <dl className="behavior-diagram__detail-list">
        <div><dt>{step.type === "decision" ? "Question" : "Title"}</dt><dd>{fullLabel}</dd></div>
        <div><dt>Kind</dt><dd>{NODE_KIND_LABELS[step.type]}</dd></div>
        {step.type === "action" && <div><dt>Intent</dt><dd>{step.intent ?? "Not specified"}</dd></div>}
        {step.type === "loop" && (
          <div>
            <dt>Condition</dt>
            <dd>{`${step.condition ?? "Not specified"}${step.maxIterations === null ? "" : ` (up to ${step.maxIterations} times)`}`}</dd>
          </div>
        )}
        {step.type === "call" && <div><dt>Call</dt><dd>{step.behaviorRef ?? "Not specified"}</dd></div>}
        {step.type === "outcome" && <div><dt>Outcome</dt><dd>{step.outcomeKind ?? "Not specified"}</dd></div>}
        <div><dt>Confidence</dt><dd>{step.confidence ?? "Not specified"}</dd></div>
        <div><dt>Acceptance criteria</dt><dd><DetailList items={step.acceptanceCriteria} empty="None recorded" /></dd></div>
        {step.type === "action" && <div><dt>Invariants</dt><dd><DetailList items={step.invariants} empty="None recorded" /></dd></div>}
        <div>
          <dt>Revision-qualified source refs</dt>
          <dd>
            {step.sourceRefs.length > 0 ? (
              <ul>
                {step.sourceRefs.map((sourceRef) => (
                  <li key={`${sourceLocation(sourceRef)}:${sourceRef.role}:${sourceRef.symbol ?? ""}`}>
                    <code>{sourceLocation(sourceRef)}</code> · {sourceRef.role}
                    {sourceRef.symbol ? ` · ${sourceRef.symbol}` : ""}
                    {sourceRef.note ? ` — ${sourceRef.note}` : ""}
                  </li>
                ))}
              </ul>
            ) : <span className="quiet">None recorded</span>}
          </dd>
        </div>
      </dl>
    </>
  );
}

function DiagramNode({
  ambiguous = false,
  allStatus,
  counterpartKeys,
  diffOverlay,
  inspectorId,
  layoutNode,
  onSelect,
  selected,
  side,
  statuses,
  step,
  verification,
}: {
  ambiguous?: boolean;
  allStatus?: "added" | "removed";
  counterpartKeys?: Set<string>;
  diffOverlay: boolean;
  inspectorId: string;
  layoutNode: LayoutNode;
  onSelect: (stepId: string) => void;
  selected: boolean;
  side: DiagramSide;
  statuses: StatusIndex;
  step: BehaviorStep;
  verification?: VerificationTargetMarker;
}) {
  const nodeStatuses = diffOverlay
    ? statusesForStep(step, side, statuses, allStatus, counterpartKeys)
    : [];
  const statusValue = nodeStatuses.length > 0 ? nodeStatuses.join(" ") : "unchanged";
  return (
    <li
      className="behavior-diagram__sequence-item"
      style={{ left: layoutNode.x, top: layoutNode.y, width: layoutNode.width, height: layoutNode.height }}
    >
      <article
        className="behavior-diagram__node"
        data-change-status={diffOverlay ? statusValue : undefined}
        data-node-kind={step.type}
        data-step-id={step.id}
        data-verification-states={verification ? markerStates(verification).join(" ") : undefined}
        data-ambiguity={ambiguous ? "open" : undefined}
      >
        <button
          aria-controls={inspectorId}
          aria-label={`${NODE_KIND_LABELS[step.type]}: ${layoutNode.fullLabel}`}
          aria-pressed={selected}
          className={[
            "behavior-diagram__shape",
            `behavior-diagram__shape--${step.type}`,
            ...nodeStatuses.map((status) => `behavior-diagram__shape--${status}`),
          ].join(" ")}
          onClick={() => onSelect(step.id)}
          title={layoutNode.fullLabel}
          type="button"
        >
          <span className="behavior-diagram__kind">{NODE_KIND_LABELS[step.type]}</span>
          <strong>{layoutNode.visibleLabel}</strong>
          {nodeStatuses.length > 0 && <span className="behavior-diagram__status">{statusText(nodeStatuses)}</span>}
          <VerificationBadges marker={verification} />
          {ambiguous && (
            <span className="behavior-diagram__ambiguity">Unresolved reconciliation ambiguity</span>
          )}
        </button>
      </article>
    </li>
  );
}

function SequenceAnchor({ anchor }: { anchor: LayoutSequenceAnchor }) {
  // Inert by construction: no handlers, no control role, no edit affordance.
  return (
    <span
      aria-hidden="true"
      className="behavior-diagram__anchor"
      data-anchor-id={anchor.id}
      data-anchor-index={anchor.index}
      data-anchor-sequence={anchor.sequence.kind}
      data-editing="disabled"
      style={{ left: anchor.x, top: anchor.y, width: anchor.width, height: anchor.height }}
    />
  );
}

const SEQUENCE_LABELS: Record<LayoutSequenceAnchor["sequence"]["kind"], string> = {
  behavior_body: "behavior body",
  decision_yes: "yes branch",
  decision_no: "no branch",
  loop_body: "loop body",
};

function EditableAnchor({
  active,
  anchor,
  onActivate,
}: {
  active: boolean;
  anchor: LayoutSequenceAnchor;
  onActivate: NonNullable<DiagramEditor["onAnchor"]>;
}) {
  // An insertion slot: activation reports only the semantic address, never coordinates.
  return (
    <button
      aria-label={`Insert a step in the ${SEQUENCE_LABELS[anchor.sequence.kind]} at position ${anchor.index + 1}`}
      aria-pressed={active}
      className="behavior-diagram__anchor behavior-diagram__anchor--editable"
      data-anchor-id={anchor.id}
      data-anchor-index={anchor.index}
      data-anchor-sequence={anchor.sequence.kind}
      data-editing="enabled"
      onClick={() => onActivate({ sequence: anchor.sequence, index: anchor.index })}
      style={{ left: anchor.x, top: anchor.y, width: anchor.width, height: anchor.height }}
      type="button"
    >
      <span className="visually-hidden">Insert</span>
    </button>
  );
}

function EmptyDiagram({ side, theme }: { side: DiagramSide; theme: DiagramTheme }) {
  const titleId = useId();
  const descriptionId = useId();
  const sideLabel = side === "before" ? "Before" : "After";
  return (
    <figure
      className="behavior-diagram behavior-diagram--absent"
      aria-describedby={descriptionId}
      aria-labelledby={titleId}
      data-diagram-side={side}
      data-diagram-theme={theme}
    >
      <figcaption id={titleId}>{sideLabel} behavior diagram</figcaption>
      <p id={descriptionId}>No behavior model exists on the {side} side.</p>
      <strong>Behavior absent</strong>
    </figure>
  );
}

interface ModelDiagramProps {
  allStatus?: "added" | "removed";
  counterpart?: BehaviorModel | null;
  diff?: SemanticDiff | null;
  model: BehaviorModel;
  onSelectStep?: (stepId: string) => void;
  selectedStepId?: string;
  side: DiagramSide;
  theme: DiagramTheme;
  verification?: VerificationOverlay | null;
  editor?: DiagramEditor;
}

function verificationIndexFor(
  verification: VerificationOverlay | null | undefined,
  model: BehaviorModel,
): VerificationIndex | null {
  return overlayAppliesTo(verification, model) ? indexVerificationOverlay(verification) : null;
}

/** Model-only base renderer. Diff, verification, and selection are optional overlays. */
export function ModelDiagram({
  allStatus,
  counterpart,
  diff,
  model,
  onSelectStep,
  selectedStepId,
  side,
  theme,
  verification,
  editor,
}: ModelDiagramProps) {
  const titleId = useId();
  const descriptionId = useId();
  const inspectorId = useId();
  const layout = compileBehaviorDiagramLayout(model);
  const steps = collectSteps(model.body);
  const [internalSelection, setInternalSelection] = useState(layout.nodes[0]?.stepId);
  const [zoom, setZoom] = useState<ZoomLevel>(100);
  const controlled = selectedStepId !== undefined;
  const currentSelection = controlled ? selectedStepId : internalSelection;
  const select = (stepId: string) => {
    if (!controlled) setInternalSelection(stepId);
    onSelectStep?.(stepId);
  };
  const selectedStep = steps.get(currentSelection ?? "") ?? steps.get(layout.nodes[0]?.stepId ?? "");
  const sideLabel = side === "before" ? "Before" : "After";
  const description = model.description ?? "Behavior steps in their logical execution order.";
  const diffOverlay = Boolean(diff);
  const statuses = statusIndex(diff);
  const counterpartKeys = semanticKeys(counterpart ?? null);
  const verificationIndex = verificationIndexFor(verification, model);
  const staleVerification = Boolean(verification) && verificationIndex === null;
  const scale = zoom / 100;
  const scaled = scaledDiagramDimensions(layout, zoom);
  return (
    <figure
      className="behavior-diagram"
      aria-describedby={descriptionId}
      aria-labelledby={titleId}
      data-diagram-side={side}
      data-diagram-theme={theme}
      data-editing={editor?.onAnchor ? "enabled" : undefined}
      data-overlays={[diffOverlay ? "diff" : "", verificationIndex ? "verification" : "", editor?.ambiguousStepIds?.size ? "ambiguity" : ""].filter(Boolean).join(" ") || "none"}
    >
      <figcaption id={titleId}>{diffOverlay ? `${sideLabel}: ${model.title}` : model.title}</figcaption>
      <p className="behavior-diagram__description" id={descriptionId}>{description}</p>
      {staleVerification && (
        <p className="behavior-diagram__stale" role="note">
          Verification records are bound to another behavior revision and are not shown here.
        </p>
      )}
      <div className="behavior-diagram__toolbar" role="group" aria-label="Diagram zoom">
        {ZOOM_LEVELS.map((level) => (
          <button aria-pressed={zoom === level} key={level} onClick={() => setZoom(level)} type="button">
            {level}%
          </button>
        ))}
      </div>
      <div className="behavior-diagram__viewport" tabIndex={0}>
        <div
          className="behavior-diagram__scaler"
          style={{ width: scaled.width, height: scaled.height }}
        >
          <div
            className="behavior-diagram__stage"
            data-layout-id={layout.id}
            style={{ width: layout.width, height: layout.height, zoom: scale }}
          >
            {layout.segments.map((segment) => (
              <div
                aria-hidden="true"
                className={[
                  "behavior-diagram__connector",
                  `behavior-diagram__connector--${segmentDirection(segment)}`,
                  segment.arrow ? "behavior-diagram__connector--arrow" : "",
                ].join(" ")}
                data-segment-id={segment.id}
                key={segment.id}
                style={segmentStyle(segment)}
              />
            ))}
            {layout.sequenceAnchors.map((anchor) =>
              editor?.onAnchor ? (
                <EditableAnchor
                  active={editor.activeAnchorId === anchor.id}
                  anchor={anchor}
                  key={anchor.id}
                  onActivate={editor.onAnchor}
                />
              ) : (
                <SequenceAnchor anchor={anchor} key={anchor.id} />
              ),
            )}
            {layout.branchLabels.map((label) => {
              const marker = verificationIndex?.byBranch.get(branchKey(label.decisionId, label.branch));
              return (
                <div
                  className="behavior-diagram__branch-label"
                  data-branch={label.branch}
                  data-decision-id={label.decisionId}
                  data-verification-states={marker ? markerStates(marker).join(" ") : undefined}
                  key={label.id}
                  style={{ left: label.x, top: label.y, width: label.width, height: label.height }}
                >
                  {label.text}
                  <VerificationBadges marker={marker} />
                </div>
              );
            })}
            {layout.placeholders.map((placeholder) => (
              <div
                aria-label={`No steps on ${placeholder.branch} branch`}
                className="behavior-diagram__empty"
                key={placeholder.id}
                role="note"
                style={{ left: placeholder.x, top: placeholder.y, width: placeholder.width, height: placeholder.height }}
              >
                No steps on this branch.
              </div>
            ))}
            {layout.loopRails.map((rail) => (
              <div
                className="behavior-diagram__loop-rail"
                key={rail.id}
                style={{ left: rail.x, top: rail.y, width: rail.width, height: rail.height }}
                title={rail.fullLabel}
              >
                {rail.visibleLabel}
              </div>
            ))}
            <ol className="behavior-diagram__sequence" aria-label={`${model.title} steps in logical order`}>
              {layout.nodes.map((layoutNode) => {
                const step = steps.get(layoutNode.stepId);
                return step ? (
                  <DiagramNode
                    allStatus={allStatus}
                    counterpartKeys={counterpartKeys}
                    diffOverlay={diffOverlay}
                    inspectorId={inspectorId}
                    key={layoutNode.id}
                    layoutNode={layoutNode}
                    onSelect={select}
                    selected={selectedStep?.id === step.id}
                    ambiguous={editor?.ambiguousStepIds?.has(step.id) ?? false}
                    side={side}
                    statuses={statuses}
                    step={step}
                    verification={verificationIndex?.byStep.get(step.id)}
                  />
                ) : null;
              })}
            </ol>
          </div>
        </div>
      </div>
      <aside className="behavior-diagram__inspector" id={inspectorId} aria-live="polite">
        <StepInspector step={selectedStep} />
        {verificationIndex && (
          <VerificationInspector
            index={verificationIndex}
            overlay={verification as VerificationOverlay}
            step={selectedStep}
          />
        )}
      </aside>
    </figure>
  );
}

function Legend() {
  return (
    <ul className="behavior-diagram__legend" aria-label="Diagram change legend">
      {STATUS_ORDER.map((status) => (
        <li className={`behavior-diagram__legend-item behavior-diagram__legend-item--${status}`} key={status}>
          {status[0].toUpperCase() + status.slice(1)}
        </li>
      ))}
    </ul>
  );
}

function ChangeSummaries({ diff }: { diff: SemanticDiff }) {
  const titleId = useId();
  return (
    <section className="behavior-diagram__summaries" aria-labelledby={titleId}>
      <h4 id={titleId}>Semantic changes</h4>
      {diff.changes.length > 0 ? (
        <ul>{diff.changes.map((change, index) => <li key={`${index}:${change.type}`}>{change.summary}</li>)}</ul>
      ) : (
        <p>No semantic changes.</p>
      )}
    </section>
  );
}

export function BehaviorDiagram(props: BehaviorDiagramProps) {
  const theme = props.theme ?? DIAGRAM_THEME;
  const shared = {
    onSelectStep: props.onSelectStep,
    selectedStepId: props.selectedStepId,
    theme,
    verification: props.verification,
  };
  if (props.model !== undefined) {
    return (
      <ModelDiagram
        {...shared}
        diff={props.diff ?? null}
        editor={props.editor}
        model={props.model}
        side={props.side ?? "after"}
      />
    );
  }
  const { before, after, diff, mode } = props;
  if (mode === "before") {
    return before
      ? <ModelDiagram {...shared} allStatus={diff.status === "removed" ? "removed" : undefined} counterpart={after} diff={diff} model={before} side="before" />
      : <EmptyDiagram side="before" theme={theme} />;
  }
  if (mode === "after") {
    return after
      ? <ModelDiagram {...shared} allStatus={diff.status === "added" ? "added" : undefined} counterpart={before} diff={diff} model={after} side="after" />
      : <EmptyDiagram side="after" theme={theme} />;
  }

  let diagrams: ReactNode;
  if (diff.status === "added" && after) {
    diagrams = <ModelDiagram {...shared} allStatus="added" diff={diff} model={after} side="after" />;
  } else if (diff.status === "removed" && before) {
    diagrams = <ModelDiagram {...shared} allStatus="removed" diff={diff} model={before} side="before" />;
  } else {
    diagrams = (
      <div className="behavior-diagram__comparison">
        {before ? <ModelDiagram {...shared} counterpart={after} diff={diff} model={before} side="before" /> : <EmptyDiagram side="before" theme={theme} />}
        {after ? <ModelDiagram {...shared} counterpart={before} diff={diff} model={after} side="after" /> : <EmptyDiagram side="after" theme={theme} />}
      </div>
    );
  }

  return (
    <section className="behavior-diagram-review" aria-label="Graphical behavior changes" data-diagram-theme={theme}>
      <Legend />
      {diagrams}
      <ChangeSummaries diff={diff} />
    </section>
  );
}
