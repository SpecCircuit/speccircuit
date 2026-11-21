import { z } from "zod";
import { SequenceRefSchema, SourceRefSchema, type SequenceRef } from "../api/schemas";

/**
 * Strict wire schemas for the corrective command union (version 2). The editor only ever
 * builds these; it never applies them, computes revisions, or derives diffs — the API
 * validates every draft. Fields the server fills with defaults are optional here so both
 * sparse editor payloads and full server echoes parse.
 */

const Identifier = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/);
const Label = z.string().min(1).max(500);
const Text = z.string().min(1).max(4_000);
const Confidence = z.enum(["high", "medium", "low"]);
const OutcomeKind = z.enum(["success", "failure", "return", "cancelled", "other"]);

const DraftCommon = {
  key: Identifier.nullable().optional(),
  sourceRefs: z.array(SourceRefSchema).optional(),
  confidence: Confidence.nullable().optional(),
  acceptanceCriteria: z.array(Text).optional(),
};

export type DraftStep =
  | { type: "action"; title: string; intent?: string | null; invariants?: string[]; key?: string | null; sourceRefs?: unknown[]; confidence?: string | null; acceptanceCriteria?: string[] }
  | { type: "decision"; question: string; yes: DraftStep[]; no: DraftStep[]; key?: string | null; sourceRefs?: unknown[]; confidence?: string | null; acceptanceCriteria?: string[] }
  | { type: "loop"; title: string; condition?: string | null; body: DraftStep[]; maxIterations?: number | null; key?: string | null; sourceRefs?: unknown[]; confidence?: string | null; acceptanceCriteria?: string[] }
  | { type: "call"; title: string; behaviorRef?: string | null; key?: string | null; sourceRefs?: unknown[]; confidence?: string | null; acceptanceCriteria?: string[] }
  | { type: "outcome"; title: string; outcomeKind?: z.infer<typeof OutcomeKind> | null; key?: string | null; sourceRefs?: unknown[]; confidence?: string | null; acceptanceCriteria?: string[] };

export const DraftStepSchema: z.ZodType<DraftStep> = z.lazy(() =>
  z.discriminatedUnion("type", [
    z.object({ ...DraftCommon, type: z.literal("action"), title: Label, intent: Text.nullable().optional(), invariants: z.array(Text).optional() }).strict(),
    z.object({ ...DraftCommon, type: z.literal("decision"), question: Label, yes: z.array(DraftStepSchema), no: z.array(DraftStepSchema) }).strict(),
    z.object({ ...DraftCommon, type: z.literal("loop"), title: Label, condition: Text.nullable().optional(), body: z.array(DraftStepSchema).min(1), maxIterations: z.number().int().positive().nullable().optional() }).strict(),
    z.object({ ...DraftCommon, type: z.literal("call"), title: Label, behaviorRef: Identifier.nullable().optional() }).strict(),
    z.object({ ...DraftCommon, type: z.literal("outcome"), title: Label, outcomeKind: OutcomeKind.nullable().optional() }).strict(),
  ]),
) as z.ZodType<DraftStep>;

const PatchCommon = {
  sourceRefs: z.array(SourceRefSchema).optional(),
  confidence: Confidence.nullable().optional(),
  acceptanceCriteria: z.array(Text).optional(),
};

export const StepPatchSchema = z.discriminatedUnion("stepType", [
  z.object({ ...PatchCommon, stepType: z.literal("action"), title: Label.optional(), intent: Text.nullable().optional(), invariants: z.array(Text).optional() }).strict(),
  z.object({ ...PatchCommon, stepType: z.literal("decision"), question: Label.optional() }).strict(),
  z.object({ ...PatchCommon, stepType: z.literal("loop"), title: Label.optional(), condition: Text.nullable().optional(), maxIterations: z.number().int().positive().nullable().optional() }).strict(),
  z.object({ ...PatchCommon, stepType: z.literal("call"), title: Label.optional(), behaviorRef: Identifier.nullable().optional() }).strict(),
  z.object({ ...PatchCommon, stepType: z.literal("outcome"), title: Label.optional(), outcomeKind: OutcomeKind.nullable().optional() }).strict(),
]);
export type StepPatch = z.infer<typeof StepPatchSchema>;

export const BehaviorPatchSchema = z
  .object({
    title: Label.optional(),
    description: Text.nullable().optional(),
    abstractionLevel: Label.nullable().optional(),
    assumptions: z.array(Text).optional(),
    unresolvedQuestions: z.array(Text).optional(),
  })
  .strict();
export type BehaviorPatch = z.infer<typeof BehaviorPatchSchema>;

const Envelope = {
  commandId: Identifier,
  reason: Text.nullable().optional(),
  evidence: z.array(SourceRefSchema).optional(),
  confidence: Confidence.nullable().optional(),
};

export const BehaviorCommandSchema = z.discriminatedUnion("type", [
  z.object({ ...Envelope, type: z.literal("insert_step"), sequence: SequenceRefSchema, index: z.number().int().nonnegative(), step: DraftStepSchema }).strict(),
  z.object({ ...Envelope, type: z.literal("remove_step"), stepId: Identifier }).strict(),
  z.object({ ...Envelope, type: z.literal("move_step"), stepId: Identifier, targetSequence: SequenceRefSchema, targetIndex: z.number().int().nonnegative() }).strict(),
  z.object({ ...Envelope, type: z.literal("update_step"), stepId: Identifier, patch: StepPatchSchema }).strict(),
  z.object({ ...Envelope, type: z.literal("replace_decision_branch"), decisionId: Identifier, branch: z.enum(["yes", "no"]), steps: z.array(DraftStepSchema) }).strict(),
  z.object({
    ...Envelope,
    type: z.literal("replace_behavior"),
    replacement: z
      .object({
        title: Label,
        description: Text.nullable().optional(),
        abstractionLevel: Label.nullable().optional(),
        body: z.array(DraftStepSchema).min(1),
        assumptions: z.array(Text).optional(),
        unresolvedQuestions: z.array(Text).optional(),
      })
      .strict(),
  }).strict(),
  z.object({ ...Envelope, type: z.literal("update_behavior"), patch: BehaviorPatchSchema }).strict(),
]);
export type BehaviorCommand = z.infer<typeof BehaviorCommandSchema>;

export type PointerKind = "current" | "desired";

/** Exactly the server's `TransactionSubmission`: origin and actor are always server-set. */
export const TransactionSubmissionSchema = z
  .object({
    transactionId: Identifier,
    baseRevision: z.string().regex(/^[0-9a-f]{64}$/),
    targetPointer: z.enum(["current", "desired"]),
    commands: z.array(BehaviorCommandSchema).min(1).max(200),
    rationale: Text.nullable().optional(),
    exceptional: z.boolean().optional(),
  })
  .strict();
export type TransactionSubmission = z.infer<typeof TransactionSubmissionSchema>;

/**
 * Keys that must never reach a request body: layout, coordinates, viewport, renderer, and
 * selection state are presentation, never behavior. Anchors reach the API only
 * as the semantic `sequence` + `index` of an insert or move command.
 */
export const FORBIDDEN_REQUEST_KEYS = [
  "x",
  "y",
  "width",
  "height",
  "layout",
  "viewport",
  "zoom",
  "scale",
  "selection",
  "selected",
  "selectedStepId",
  "renderer",
  "collapsed",
  "anchorId",
  "anchorIndex",
  "coordinates",
] as const;

export function forbiddenKeysIn(value: unknown, path = "$"): string[] {
  const found: string[] = [];
  if (Array.isArray(value)) {
    value.forEach((item, index) => found.push(...forbiddenKeysIn(item, `${path}[${index}]`)));
  } else if (value !== null && typeof value === "object") {
    for (const [key, item] of Object.entries(value)) {
      if ((FORBIDDEN_REQUEST_KEYS as readonly string[]).includes(key)) found.push(`${path}.${key}`);
      found.push(...forbiddenKeysIn(item, `${path}.${key}`));
    }
  }
  return found;
}

export function sequenceLabel(sequence: SequenceRef): string {
  if (sequence.kind === "behavior_body") return "behavior body";
  if (sequence.kind === "decision_yes") return `yes branch of ${sequence.decisionId}`;
  if (sequence.kind === "decision_no") return `no branch of ${sequence.decisionId}`;
  return `loop body of ${sequence.loopId}`;
}
