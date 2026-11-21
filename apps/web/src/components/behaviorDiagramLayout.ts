import type { BehaviorModel, BehaviorStep, SequenceRef } from "../api/schemas";

export const DIAGRAM_LAYOUT = {
  anchorHeight: 16,
  anchorWidth: 24,
  branchGap: 104,
  branchLabelHeight: 24,
  branchLabelWidth: 44,
  compactLabelLimit: 64,
  emptyHeight: 48,
  emptyWidth: 176,
  loopRailGap: 32,
  loopRailHeight: 56,
  loopRailLabelLimit: 44,
  loopRailWidth: 224,
  minimumNodeWidth: 288,
  padding: 40,
  verticalGap: 64,
} as const;

export const NODE_GEOMETRY: Record<BehaviorStep["type"], { width: number; height: number }> = {
  action: { width: 288, height: 112 },
  decision: { width: 320, height: 136 },
  loop: { width: 288, height: 112 },
  call: { width: 288, height: 112 },
  outcome: { width: 288, height: 96 },
};

export interface LayoutRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface LayoutNode extends LayoutRect {
  id: string;
  stepId: string;
  kind: BehaviorStep["type"];
  fullLabel: string;
  visibleLabel: string;
}

export interface LayoutSegment {
  id: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  arrow?: "end";
}

export interface LayoutBranchLabel extends LayoutRect {
  id: string;
  decisionId: string;
  branch: "yes" | "no";
  text: "Yes" | "No";
}

export interface LayoutPlaceholder extends LayoutRect {
  id: string;
  decisionId: string;
  branch: "yes" | "no";
  text: string;
}

export interface LayoutLoopRail extends LayoutRect {
  id: string;
  loopId: string;
  fullLabel: string;
  visibleLabel: string;
}

/**
 * A semantic insertion slot: `sequence` plus `index` is exactly the addressing an
 * `InsertStepCommand` uses. Anchors are derived layout only; renders them inert and
 * attaches no gesture, so nothing here can emit a live command.
 */
export interface LayoutSequenceAnchor extends LayoutRect {
  id: string;
  sequence: SequenceRef;
  index: number;
  enabled: false;
}

export interface BehaviorPresentationLayout {
  id: string;
  width: number;
  height: number;
  nodes: LayoutNode[];
  segments: LayoutSegment[];
  branchLabels: LayoutBranchLabel[];
  placeholders: LayoutPlaceholder[];
  loopRails: LayoutLoopRail[];
  sequenceAnchors: LayoutSequenceAnchor[];
}

interface LayoutBlock {
  nodes: LayoutNode[];
  segments: LayoutSegment[];
  branchLabels: LayoutBranchLabel[];
  placeholders: LayoutPlaceholder[];
  loopRails: LayoutLoopRail[];
  sequenceAnchors: LayoutSequenceAnchor[];
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
  entryY: number;
  exitY: number;
  entryId: string;
  exitId: string;
}

function stepLabel(step: BehaviorStep): string {
  return step.type === "decision" ? step.question : step.title;
}

export function sequenceRefKey(sequence: SequenceRef): string {
  if (sequence.kind === "behavior_body") return "behavior_body";
  if (sequence.kind === "loop_body") return `loop_body:${sequence.loopId}`;
  return `${sequence.kind}:${sequence.decisionId}`;
}

function anchorAt(sequence: SequenceRef, index: number, y: number): LayoutSequenceAnchor {
  return {
    id: `anchor:${sequenceRefKey(sequence)}:${index}`,
    sequence,
    index,
    enabled: false,
    x: -DIAGRAM_LAYOUT.anchorWidth / 2,
    y: Math.round(y - DIAGRAM_LAYOUT.anchorHeight / 2),
    width: DIAGRAM_LAYOUT.anchorWidth,
    height: DIAGRAM_LAYOUT.anchorHeight,
  };
}

export function compactPresentationLabel(
  label: string,
  limit: number = DIAGRAM_LAYOUT.compactLabelLimit,
): string {
  const normalized = label.trim().replace(/\s+/g, " ");
  if (normalized.length <= limit) return normalized;
  const available = Math.max(1, limit - 1);
  const candidate = normalized.slice(0, available + 1);
  const boundary = candidate.lastIndexOf(" ");
  const cut = boundary >= Math.floor(available * 0.55) ? boundary : available;
  return `${normalized.slice(0, cut).trimEnd()}…`;
}

function bounds(block: Omit<LayoutBlock, "minX" | "maxX" | "minY" | "maxY">): LayoutBlock {
  const xs: number[] = [];
  const ys: number[] = [];
  const addRect = ({ x, y, width, height }: LayoutRect) => {
    xs.push(x, x + width);
    ys.push(y, y + height);
  };
  block.nodes.forEach(addRect);
  block.branchLabels.forEach(addRect);
  block.placeholders.forEach(addRect);
  block.loopRails.forEach(addRect);
  // Anchors sit inside gaps the other rectangles already span, so they never widen bounds.
  for (const segment of block.segments) {
    xs.push(segment.x1, segment.x2);
    ys.push(segment.y1, segment.y2);
  }
  return {
    ...block,
    minX: Math.min(...xs),
    maxX: Math.max(...xs),
    minY: Math.min(...ys),
    maxY: Math.max(...ys),
  };
}

function translateBlock(block: LayoutBlock, dx: number, dy: number): LayoutBlock {
  const moveRect = <T extends LayoutRect>(rect: T): T => ({
    ...rect,
    x: rect.x + dx,
    y: rect.y + dy,
  });
  return {
    ...block,
    nodes: block.nodes.map(moveRect),
    segments: block.segments.map((segment) => ({
      ...segment,
      x1: segment.x1 + dx,
      y1: segment.y1 + dy,
      x2: segment.x2 + dx,
      y2: segment.y2 + dy,
    })),
    branchLabels: block.branchLabels.map(moveRect),
    placeholders: block.placeholders.map(moveRect),
    loopRails: block.loopRails.map(moveRect),
    sequenceAnchors: block.sequenceAnchors.map(moveRect),
    minX: block.minX + dx,
    maxX: block.maxX + dx,
    minY: block.minY + dy,
    maxY: block.maxY + dy,
    entryY: block.entryY + dy,
    exitY: block.exitY + dy,
  };
}

function emptyBranch(decisionId: string, branch: "yes" | "no"): LayoutBlock {
  const placeholder: LayoutPlaceholder = {
    id: `placeholder:${decisionId}:${branch}`,
    decisionId,
    branch,
    text: "No steps",
    x: -DIAGRAM_LAYOUT.emptyWidth / 2,
    y: 0,
    width: DIAGRAM_LAYOUT.emptyWidth,
    height: DIAGRAM_LAYOUT.emptyHeight,
  };
  const sequence: SequenceRef =
    branch === "yes" ? { kind: "decision_yes", decisionId } : { kind: "decision_no", decisionId };
  return bounds({
    nodes: [],
    segments: [],
    branchLabels: [],
    placeholders: [placeholder],
    loopRails: [],
    sequenceAnchors: [anchorAt(sequence, 0, DIAGRAM_LAYOUT.emptyHeight / 2)],
    entryY: 0,
    exitY: DIAGRAM_LAYOUT.emptyHeight,
    entryId: placeholder.id,
    exitId: placeholder.id,
  });
}

function simpleStep(step: BehaviorStep): LayoutBlock {
  const geometry = NODE_GEOMETRY[step.type];
  const fullLabel = stepLabel(step);
  const node: LayoutNode = {
    id: `node:${step.id}`,
    stepId: step.id,
    kind: step.type,
    fullLabel,
    visibleLabel: compactPresentationLabel(fullLabel),
    x: -geometry.width / 2,
    y: 0,
    ...geometry,
  };
  return bounds({
    nodes: [node],
    segments: [],
    branchLabels: [],
    placeholders: [],
    loopRails: [],
    sequenceAnchors: [],
    entryY: 0,
    exitY: geometry.height,
    entryId: step.id,
    exitId: step.id,
  });
}

function decisionStep(step: Extract<BehaviorStep, { type: "decision" }>): LayoutBlock {
  const header = simpleStep(step);
  const branchY = NODE_GEOMETRY.decision.height + DIAGRAM_LAYOUT.verticalGap;
  const yes = translateBlock(
    step.yes.length > 0
      ? layoutSequence(step.yes, { kind: "decision_yes", decisionId: step.id })
      : emptyBranch(step.id, "yes"),
    0,
    branchY,
  );
  const noBase = step.no.length > 0
    ? layoutSequence(step.no, { kind: "decision_no", decisionId: step.id })
    : emptyBranch(step.id, "no");
  const noX = Math.max(
    NODE_GEOMETRY.decision.width / 2 + DIAGRAM_LAYOUT.branchGap - noBase.minX,
    yes.maxX + DIAGRAM_LAYOUT.branchGap - noBase.minX,
  );
  const no = translateBlock(noBase, noX, branchY);
  const headerBottom = NODE_GEOMETRY.decision.height;
  const forkY = headerBottom + DIAGRAM_LAYOUT.verticalGap / 2;
  const rejoinY = Math.max(yes.exitY, no.exitY) + DIAGRAM_LAYOUT.verticalGap / 2;
  const yesLabel: LayoutBranchLabel = {
    id: `branch-label:${step.id}:yes`,
    decisionId: step.id,
    branch: "yes",
    text: "Yes",
    x: DIAGRAM_LAYOUT.branchLabelWidth / 2,
    y: headerBottom + 5,
    width: DIAGRAM_LAYOUT.branchLabelWidth,
    height: DIAGRAM_LAYOUT.branchLabelHeight,
  };
  const noLabel: LayoutBranchLabel = {
    id: `branch-label:${step.id}:no`,
    decisionId: step.id,
    branch: "no",
    text: "No",
    x: noX / 2 - DIAGRAM_LAYOUT.branchLabelWidth / 2,
    y: forkY - DIAGRAM_LAYOUT.branchLabelHeight - 4,
    width: DIAGRAM_LAYOUT.branchLabelWidth,
    height: DIAGRAM_LAYOUT.branchLabelHeight,
  };
  return bounds({
    nodes: [...header.nodes, ...yes.nodes, ...no.nodes],
    segments: [
      ...header.segments,
      ...yes.segments,
      ...no.segments,
      { id: `segment:${step.id}:stem`, x1: 0, y1: headerBottom, x2: 0, y2: forkY },
      { id: `segment:${step.id}:no-out`, x1: 0, y1: forkY, x2: noX, y2: forkY },
      { id: `segment:${step.id}:yes-in`, x1: 0, y1: forkY, x2: 0, y2: yes.entryY, arrow: "end" },
      { id: `segment:${step.id}:no-in`, x1: noX, y1: forkY, x2: noX, y2: no.entryY, arrow: "end" },
      { id: `segment:${step.id}:yes-out`, x1: 0, y1: yes.exitY, x2: 0, y2: rejoinY },
      { id: `segment:${step.id}:no-down`, x1: noX, y1: no.exitY, x2: noX, y2: rejoinY },
      { id: `segment:${step.id}:rejoin`, x1: noX, y1: rejoinY, x2: 0, y2: rejoinY },
    ],
    branchLabels: [...yes.branchLabels, ...no.branchLabels, yesLabel, noLabel],
    placeholders: [...yes.placeholders, ...no.placeholders],
    loopRails: [...yes.loopRails, ...no.loopRails],
    sequenceAnchors: [...yes.sequenceAnchors, ...no.sequenceAnchors],
    entryY: 0,
    exitY: rejoinY,
    entryId: step.id,
    exitId: step.id,
  });
}

function loopStep(step: Extract<BehaviorStep, { type: "loop" }>): LayoutBlock {
  const header = simpleStep(step);
  const bodyY = NODE_GEOMETRY.loop.height + DIAGRAM_LAYOUT.verticalGap;
  const body = translateBlock(
    layoutSequence(step.body, { kind: "loop_body", loopId: step.id }),
    0,
    bodyY,
  );
  const railCenterX = body.maxX + DIAGRAM_LAYOUT.loopRailGap + DIAGRAM_LAYOUT.loopRailWidth / 2;
  const returnY = body.exitY + DIAGRAM_LAYOUT.verticalGap / 2;
  const condition = step.condition ?? "Loop condition remains true";
  const iterations = step.maxIterations === null ? "" : ` · up to ${step.maxIterations} times`;
  const fullLabel = `${condition}${iterations}`;
  const rail: LayoutLoopRail = {
    id: `loop-rail:${step.id}`,
    loopId: step.id,
    fullLabel,
    visibleLabel: compactPresentationLabel(fullLabel, DIAGRAM_LAYOUT.loopRailLabelLimit),
    x: railCenterX - DIAGRAM_LAYOUT.loopRailWidth / 2,
    y: NODE_GEOMETRY.loop.height + 12,
    width: DIAGRAM_LAYOUT.loopRailWidth,
    height: DIAGRAM_LAYOUT.loopRailHeight,
  };
  return bounds({
    nodes: [...header.nodes, ...body.nodes],
    segments: [
      ...header.segments,
      ...body.segments,
      { id: `segment:${step.id}:body-in`, x1: 0, y1: NODE_GEOMETRY.loop.height, x2: 0, y2: body.entryY, arrow: "end" },
      { id: `segment:${step.id}:continue`, x1: 0, y1: body.exitY, x2: 0, y2: returnY },
      { id: `segment:${step.id}:return-out`, x1: 0, y1: body.exitY, x2: railCenterX, y2: body.exitY },
      { id: `segment:${step.id}:return-up`, x1: railCenterX, y1: body.exitY, x2: railCenterX, y2: NODE_GEOMETRY.loop.height / 2 },
      { id: `segment:${step.id}:return-in`, x1: railCenterX, y1: NODE_GEOMETRY.loop.height / 2, x2: NODE_GEOMETRY.loop.width / 2, y2: NODE_GEOMETRY.loop.height / 2, arrow: "end" },
    ],
    branchLabels: body.branchLabels,
    placeholders: body.placeholders,
    loopRails: [...body.loopRails, rail],
    sequenceAnchors: body.sequenceAnchors,
    entryY: 0,
    exitY: returnY,
    entryId: step.id,
    exitId: step.id,
  });
}

function layoutStep(step: BehaviorStep): LayoutBlock {
  if (step.type === "decision") return decisionStep(step);
  if (step.type === "loop") return loopStep(step);
  return simpleStep(step);
}

function layoutSequence(steps: BehaviorStep[], sequence: SequenceRef): LayoutBlock {
  if (steps.length === 0) throw new Error("Cannot lay out an empty sequence");
  const blocks: LayoutBlock[] = [];
  const flowSegments: LayoutSegment[] = [];
  const anchors: LayoutSequenceAnchor[] = [];
  let cursorY = 0;
  let previous: LayoutBlock | undefined;
  for (const [index, step] of steps.entries()) {
    const block = translateBlock(layoutStep(step), 0, cursorY);
    if (previous) {
      flowSegments.push({
        id: `segment:flow:${previous.exitId}:${block.entryId}`,
        x1: 0,
        y1: previous.exitY,
        x2: 0,
        y2: block.entryY,
        arrow: "end",
      });
      anchors.push(anchorAt(sequence, index, (previous.exitY + block.entryY) / 2));
    } else {
      anchors.push(anchorAt(sequence, 0, block.entryY - DIAGRAM_LAYOUT.verticalGap / 4));
    }
    blocks.push(block);
    previous = block;
    cursorY = block.exitY + DIAGRAM_LAYOUT.verticalGap;
  }
  const first = blocks[0];
  const last = blocks[blocks.length - 1];
  anchors.push(anchorAt(sequence, steps.length, last.exitY + DIAGRAM_LAYOUT.verticalGap / 4));
  return bounds({
    nodes: blocks.flatMap((block) => block.nodes),
    segments: [...blocks.flatMap((block) => block.segments), ...flowSegments],
    branchLabels: blocks.flatMap((block) => block.branchLabels),
    placeholders: blocks.flatMap((block) => block.placeholders),
    loopRails: blocks.flatMap((block) => block.loopRails),
    sequenceAnchors: [...blocks.flatMap((block) => block.sequenceAnchors), ...anchors],
    entryY: first.entryY,
    exitY: last.exitY,
    entryId: first.entryId,
    exitId: last.exitId,
  });
}

export function scaledDiagramDimensions(
  layout: Pick<BehaviorPresentationLayout, "height" | "width">,
  zoomPercent: number,
): { height: number; width: number } {
  const scale = zoomPercent / 100;
  return { height: layout.height * scale, width: layout.width * scale };
}

export function compileBehaviorDiagramLayout(model: BehaviorModel): BehaviorPresentationLayout {
  const raw = layoutSequence(model.body, { kind: "behavior_body" });
  const dx = DIAGRAM_LAYOUT.padding - raw.minX;
  const dy = DIAGRAM_LAYOUT.padding - raw.minY;
  const normalized = translateBlock(raw, dx, dy);
  return {
    id: `layout:${model.id}:${model.revision}`,
    width: Math.ceil(normalized.maxX + DIAGRAM_LAYOUT.padding),
    height: Math.ceil(normalized.maxY + DIAGRAM_LAYOUT.padding),
    nodes: normalized.nodes,
    segments: normalized.segments,
    branchLabels: normalized.branchLabels,
    placeholders: normalized.placeholders,
    loopRails: normalized.loopRails,
    sequenceAnchors: normalized.sequenceAnchors,
  };
}
