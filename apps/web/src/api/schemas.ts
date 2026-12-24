import { z } from "zod";

const IdSchema = z.union([z.string(), z.number()]).transform(String);
const ScalarSchema = z.union([z.string(), z.number()]);
const OptionalStringSchema = z.string().nullable().optional();
const OptionalScalarSchema = ScalarSchema.nullable().optional();
const GitObjectIdSchema = z.string().regex(/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/);
const Sha256Schema = z.string().regex(/^[0-9a-f]{64}$/);
const IdentifierSchema = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/);
const LabelSchema = z.string().min(1).max(500);
const TextSchema = z.string().min(1).max(4_000);
const CountSchema = z.number().int().nonnegative();

export const BehaviorComparisonCountsSchema = z
  .object({
    modifiedBehaviors: CountSchema,
    addedBehaviors: CountSchema,
    removedBehaviors: CountSchema,
    uncertainBehaviors: CountSchema,
  })
  .strict();

const BehaviorComparisonRunCountsSchema = z
  .object({
    modified_behaviors: CountSchema,
    added_behaviors: CountSchema,
    removed_behaviors: CountSchema,
    uncertain_behaviors: CountSchema,
  })
  .strict();

export const BehaviorComparisonSummarySchema = z
  .object({
    comparison_id: IdentifierSchema,
    content_sha: Sha256Schema,
    base_sha: GitObjectIdSchema,
    head_sha: GitObjectIdSchema,
    status: z.enum(["complete", "partial", "failed"]),
    item_count: CountSchema,
    counts: BehaviorComparisonRunCountsSchema,
    schema_version: z.literal(1),
    format: z.literal("drakon_text_v1"),
  })
  .strict()
  .superRefine((summary, context) => {
    const counted =
      summary.counts.modified_behaviors +
      summary.counts.added_behaviors +
      summary.counts.removed_behaviors +
      summary.counts.uncertain_behaviors;
    if (counted !== summary.item_count) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "behavior comparison counts must equal item_count",
        path: ["counts"],
      });
    }
  });

export const BehaviorTextProjectionSchema = z
  .object({
    format: z.literal("drakon_text_v1"),
    before: z.string(),
    changes: z.string(),
    after: z.string(),
  })
  .strict();

const ConfidenceSchema = z.enum(["high", "medium", "low"]);
const NullableTextSchema = TextSchema.nullable();
const NullableLabelSchema = LabelSchema.nullable();

export const SourceRefSchema = z
  .object({
    repoRelativePath: z.string().min(1).max(1_024),
    revision: GitObjectIdSchema,
    startLine: z.number().int().positive().nullable(),
    endLine: z.number().int().positive().nullable(),
    symbol: NullableLabelSchema,
    role: z.enum(["implementation", "caller", "test", "config", "other"]),
    note: NullableTextSchema,
  })
  .strict()
  .superRefine((source, context) => {
    const parts = source.repoRelativePath.split("/");
    if (
      source.repoRelativePath.startsWith("/") ||
      source.repoRelativePath.includes("\\") ||
      /^[A-Za-z]:/.test(source.repoRelativePath) ||
      parts.some((part) => part === "" || part === "." || part === "..")
    ) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "source path must be a normalized repository-relative POSIX path",
        path: ["repoRelativePath"],
      });
    }
    if (source.endLine !== null && source.startLine === null) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "endLine requires startLine",
        path: ["endLine"],
      });
    } else if (
      source.endLine !== null &&
      source.startLine !== null &&
      source.endLine < source.startLine
    ) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "endLine must not precede startLine",
        path: ["endLine"],
      });
    }
  });

type BehaviorStepWire =
  | {
      id: string;
      sourceRefs: SourceRef[];
      confidence: z.infer<typeof ConfidenceSchema> | null;
      acceptanceCriteria: string[];
      type: "action";
      title: string;
      intent: string | null;
      invariants: string[];
    }
  | {
      id: string;
      sourceRefs: SourceRef[];
      confidence: z.infer<typeof ConfidenceSchema> | null;
      acceptanceCriteria: string[];
      type: "decision";
      question: string;
      yes: BehaviorStepWire[];
      no: BehaviorStepWire[];
    }
  | {
      id: string;
      sourceRefs: SourceRef[];
      confidence: z.infer<typeof ConfidenceSchema> | null;
      acceptanceCriteria: string[];
      type: "loop";
      title: string;
      condition: string | null;
      body: BehaviorStepWire[];
      maxIterations: number | null;
    }
  | {
      id: string;
      sourceRefs: SourceRef[];
      confidence: z.infer<typeof ConfidenceSchema> | null;
      acceptanceCriteria: string[];
      type: "call";
      title: string;
      behaviorRef: string | null;
    }
  | {
      id: string;
      sourceRefs: SourceRef[];
      confidence: z.infer<typeof ConfidenceSchema> | null;
      acceptanceCriteria: string[];
      type: "outcome";
      title: string;
      outcomeKind: "success" | "failure" | "return" | "cancelled" | "other" | null;
    };

const CommonStepFields = {
  id: IdentifierSchema,
  sourceRefs: z.array(SourceRefSchema),
  confidence: ConfidenceSchema.nullable(),
  acceptanceCriteria: z.array(TextSchema),
};

export const BehaviorStepSchema: z.ZodType<BehaviorStepWire> = z.lazy(() =>
  z.discriminatedUnion("type", [
    z.object({
      ...CommonStepFields,
      type: z.literal("action"),
      title: LabelSchema,
      intent: NullableTextSchema,
      invariants: z.array(TextSchema),
    }).strict(),
    z.object({
      ...CommonStepFields,
      type: z.literal("decision"),
      question: LabelSchema,
      yes: z.array(BehaviorStepSchema),
      no: z.array(BehaviorStepSchema),
    }).strict(),
    z.object({
      ...CommonStepFields,
      type: z.literal("loop"),
      title: LabelSchema,
      condition: NullableTextSchema,
      body: z.array(BehaviorStepSchema).min(1),
      maxIterations: z.number().int().positive().nullable(),
    }).strict(),
    z.object({
      ...CommonStepFields,
      type: z.literal("call"),
      title: LabelSchema,
      behaviorRef: IdentifierSchema.nullable(),
    }).strict(),
    z.object({
      ...CommonStepFields,
      type: z.literal("outcome"),
      title: LabelSchema,
      outcomeKind: z.enum(["success", "failure", "return", "cancelled", "other"]).nullable(),
    }).strict(),
  ]),
);

export const BehaviorModelSchema = z
  .object({
    schemaVersion: z.literal(1),
    id: IdentifierSchema,
    title: LabelSchema,
    description: NullableTextSchema,
    abstractionLevel: NullableLabelSchema,
    revision: Sha256Schema,
    body: z.array(BehaviorStepSchema).min(1),
    assumptions: z.array(TextSchema),
    unresolvedQuestions: z.array(TextSchema),
  })
  .strict()
  .superRefine((model, context) => {
    const ids = new Set<string>();
    let count = 0;
    const visit = (steps: BehaviorStepWire[], depth: number, path: (string | number)[]) => {
      if (depth > 20) {
        context.addIssue({
          code: z.ZodIssueCode.custom,
          message: "behavior nesting exceeds maximum depth 20",
          path,
        });
        return;
      }
      for (let index = 0; index < steps.length; index += 1) {
        const step = steps[index];
        const stepPath = [...path, index];
        count += 1;
        if (ids.has(step.id)) {
          context.addIssue({
            code: z.ZodIssueCode.custom,
            message: "step IDs must be unique within a behavior",
            path: [...stepPath, "id"],
          });
        }
        ids.add(step.id);
        if (step.type === "decision") {
          visit(step.yes, depth + 1, [...stepPath, "yes"]);
          visit(step.no, depth + 1, [...stepPath, "no"]);
        } else if (step.type === "loop") {
          visit(step.body, depth + 1, [...stepPath, "body"]);
        }
      }
    };
    visit(model.body, 1, ["body"]);
    if (count > 1_000) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "behavior exceeds maximum step count 1000",
        path: ["body"],
      });
    }
  });

export const SequenceRefSchema = z.discriminatedUnion("kind", [
  z.object({ kind: z.literal("behavior_body") }).strict(),
  z.object({ kind: z.literal("decision_yes"), decisionId: IdentifierSchema }).strict(),
  z.object({ kind: z.literal("decision_no"), decisionId: IdentifierSchema }).strict(),
  z.object({ kind: z.literal("loop_body"), loopId: IdentifierSchema }).strict(),
]);

const DiffScalarSchema = z.union([z.string(), z.number().finite(), z.boolean(), z.null()]);
const DiffValueSchema = z.union([DiffScalarSchema, z.array(DiffScalarSchema)]);
export const FieldChangeSchema = z
  .object({
    field: z.string().min(1).max(128),
    before: DiffValueSchema,
    after: DiffValueSchema,
  })
  .strict();

export const SemanticChangeSchema = z.discriminatedUnion("type", [
  z.object({
    type: z.literal("step_added"),
    stepId: IdentifierSchema,
    location: SequenceRefSchema,
    index: z.number().int().nonnegative(),
    summary: TextSchema,
  }).strict(),
  z.object({
    type: z.literal("step_removed"),
    stepId: IdentifierSchema,
    location: SequenceRefSchema,
    index: z.number().int().nonnegative(),
    summary: TextSchema,
  }).strict(),
  z.object({
    type: z.literal("step_moved"),
    stepId: IdentifierSchema,
    from: SequenceRefSchema,
    to: SequenceRefSchema,
    fromIndex: z.number().int().nonnegative(),
    toIndex: z.number().int().nonnegative(),
    summary: TextSchema,
  }).strict(),
  z.object({
    type: z.literal("step_changed"),
    stepId: IdentifierSchema,
    fields: z.array(FieldChangeSchema).min(1),
    summary: TextSchema,
  }).strict(),
  z.object({
    type: z.literal("behavior_changed"),
    fields: z.array(FieldChangeSchema).min(1),
    summary: TextSchema,
  }).strict(),
  z.object({ type: z.literal("behavior_added"), summary: TextSchema }).strict(),
  z.object({ type: z.literal("behavior_removed"), summary: TextSchema }).strict(),
]);

export const SemanticDiffSchema = z
  .object({
    behaviorId: IdentifierSchema,
    baseRevision: Sha256Schema.nullable(),
    targetRevision: Sha256Schema.nullable(),
    status: z.enum(["no_changes", "modified", "added", "removed"]),
    changes: z.array(SemanticChangeSchema),
  })
  .strict()
  .superRefine((diff, context) => {
    const presence = diff.changes.filter(
      (change) => change.type === "behavior_added" || change.type === "behavior_removed",
    );
    const issue = (message: string, path: (string | number)[] = ["status"]) =>
      context.addIssue({ code: z.ZodIssueCode.custom, message, path });
    if (diff.status === "no_changes") {
      if (!diff.baseRevision || !diff.targetRevision) issue("no_changes requires both revisions");
      if (diff.baseRevision !== diff.targetRevision) issue("no_changes requires equal revisions");
      if (diff.changes.length > 0) issue("no_changes cannot contain changes", ["changes"]);
    } else if (diff.status === "modified") {
      if (!diff.baseRevision || !diff.targetRevision) issue("modified requires both revisions");
      if (diff.baseRevision === diff.targetRevision) issue("modified requires different revisions");
      if (diff.changes.length === 0) issue("modified requires changes", ["changes"]);
      if (presence.length > 0) issue("modified cannot contain presence changes", ["changes"]);
    } else if (diff.status === "added") {
      if (diff.baseRevision !== null || diff.targetRevision === null) {
        issue("added requires only a target revision");
      }
      if (diff.changes.length !== 1 || diff.changes[0]?.type !== "behavior_added") {
        issue("added requires exactly one behavior_added change", ["changes"]);
      }
    } else {
      if (diff.baseRevision === null || diff.targetRevision !== null) {
        issue("removed requires only a base revision");
      }
      if (diff.changes.length !== 1 || diff.changes[0]?.type !== "behavior_removed") {
        issue("removed requires exactly one behavior_removed change", ["changes"]);
      }
    }
  });

export const BehaviorComparisonItemSchema = z
  .object({
    id: IdentifierSchema,
    title: LabelSchema,
    classification: z.enum([
      "behavior_added",
      "behavior_removed",
      "behavior_modified",
      "possibly_behavioral",
    ]),
    confidence: ConfidenceSchema,
    before: BehaviorModelSchema.nullable(),
    after: BehaviorModelSchema.nullable(),
    diff: SemanticDiffSchema,
    textProjection: BehaviorTextProjectionSchema,
    summary: TextSchema,
    assumptions: z.array(TextSchema),
    unresolvedQuestions: z.array(TextSchema),
    coverageNotes: z.array(TextSchema),
  })
  .strict()
  .superRefine((item, context) => {
    const expected = {
      behavior_added: { status: "added", before: false, after: true },
      behavior_removed: { status: "removed", before: true, after: false },
      behavior_modified: { status: "modified", before: true, after: true },
      possibly_behavioral: { status: "modified", before: true, after: true },
    } as const;
    const shape = expected[item.classification];
    if (
      item.diff.status !== shape.status ||
      Boolean(item.before) !== shape.before ||
      Boolean(item.after) !== shape.after
    ) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "classification, model presence, and diff status are inconsistent",
        path: ["diff", "status"],
      });
    }
    for (const [side, model, revision] of [
      ["before", item.before, item.diff.baseRevision],
      ["after", item.after, item.diff.targetRevision],
    ] as const) {
      if (model && (model.id !== item.diff.behaviorId || model.revision !== revision)) {
        context.addIssue({
          code: z.ZodIssueCode.custom,
          message: `${side} model identity or revision does not match diff`,
          path: [side],
        });
      }
    }
    const ids = (model: z.infer<typeof BehaviorModelSchema> | null) => {
      const result = new Set<string>();
      const visit = (steps: BehaviorStepWire[]) => {
        for (const step of steps) {
          result.add(step.id);
          if (step.type === "decision") visit([...step.yes, ...step.no]);
          else if (step.type === "loop") visit(step.body);
        }
      };
      if (model) visit(model.body);
      return result;
    };
    const beforeIds = ids(item.before);
    const afterIds = ids(item.after);
    item.diff.changes.forEach((change, index) => {
      if (!("stepId" in change)) return;
      const valid = change.type === "step_added"
        ? afterIds.has(change.stepId) && !beforeIds.has(change.stepId)
        : change.type === "step_removed"
          ? beforeIds.has(change.stepId) && !afterIds.has(change.stepId)
          : beforeIds.has(change.stepId) && afterIds.has(change.stepId);
      if (!valid) {
        context.addIssue({
          code: z.ZodIssueCode.custom,
          message: "diff change references an inconsistent step identity",
          path: ["diff", "changes", index, "stepId"],
        });
      }
    });
  });

export const BehaviorComparisonSchema = z
  .object({
    schemaVersion: z.literal(1),
    id: IdentifierSchema,
    origin: z.literal("git_revision_comparison"),
    repository: LabelSchema,
    baseSha: GitObjectIdSchema,
    headSha: GitObjectIdSchema,
    status: z.enum(["complete", "partial", "failed"]),
    summary: BehaviorComparisonCountsSchema,
    behaviors: z.array(BehaviorComparisonItemSchema),
    nonBehavioralSummary: z.array(TextSchema),
    coverageNotes: z.array(TextSchema),
  })
  .strict()
  .superRefine((comparison, context) => {
    const itemIds = comparison.behaviors.map((item) => item.id);
    if (new Set(itemIds).size !== itemIds.length) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "behavior comparison item IDs must be unique",
        path: ["behaviors"],
      });
    }
    const allowedRevisions = new Set([comparison.baseSha, comparison.headSha]);
    const visitSources = (steps: BehaviorStepWire[], itemIndex: number, side: string) => {
      for (const step of steps) {
        step.sourceRefs.forEach((source, sourceIndex) => {
          if (!allowedRevisions.has(source.revision)) {
            context.addIssue({
              code: z.ZodIssueCode.custom,
              message: "behavior evidence revision must match comparison base or head",
              path: ["behaviors", itemIndex, side, "sourceRefs", sourceIndex, "revision"],
            });
          }
        });
        if (step.type === "decision") visitSources([...step.yes, ...step.no], itemIndex, side);
        else if (step.type === "loop") visitSources(step.body, itemIndex, side);
      }
    };
    comparison.behaviors.forEach((item, itemIndex) => {
      if (item.before) visitSources(item.before.body, itemIndex, "before");
      if (item.after) visitSources(item.after.body, itemIndex, "after");
    });
    const expected = {
      modifiedBehaviors: comparison.behaviors.filter(
        (item) => item.classification === "behavior_modified",
      ).length,
      addedBehaviors: comparison.behaviors.filter(
        (item) => item.classification === "behavior_added",
      ).length,
      removedBehaviors: comparison.behaviors.filter(
        (item) => item.classification === "behavior_removed",
      ).length,
      uncertainBehaviors: comparison.behaviors.filter(
        (item) => item.classification === "possibly_behavioral",
      ).length,
    };
    for (const key of Object.keys(expected) as Array<keyof typeof expected>) {
      if (comparison.summary[key] !== expected[key]) {
        context.addIssue({
          code: z.ZodIssueCode.custom,
          message: `${key} does not match behaviors`,
          path: ["summary", key],
        });
      }
    }
    if (comparison.baseSha === comparison.headSha) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "baseSha and headSha must differ",
        path: ["headSha"],
      });
    }
    if (comparison.status === "failed" && comparison.behaviors.length > 0) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "failed comparisons cannot contain behaviors",
        path: ["behaviors"],
      });
    }
  });

export const BehaviorComparisonEnvelopeSchema = z
  .object({
    state: z.enum(["available", "pending", "failed", "not_analyzed"]),
    runId: z.string().min(1),
    comparison: BehaviorComparisonSchema.nullable(),
  })
  .strict()
  .superRefine((envelope, context) => {
    if (envelope.state === "available" && envelope.comparison === null) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "available comparisons require an artifact",
        path: ["comparison"],
      });
    }
    if (
      ["pending", "not_analyzed"].includes(envelope.state) &&
      envelope.comparison !== null
    ) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: `${envelope.state} comparisons cannot include an artifact`,
        path: ["comparison"],
      });
    }
    if (
      envelope.state === "failed" &&
      envelope.comparison !== null &&
      envelope.comparison.status !== "failed"
    ) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "failed comparison artifacts must have failed status",
        path: ["comparison", "status"],
      });
    }
  });

export const ReviewFeedbackVerdictSchema = z.enum([
  "helpful_correct",
  "partially_correct",
  "incorrect",
  "missed_behavior",
  "false_positive",
]);

export const ReviewFeedbackSchema = z
  .object({
    schemaVersion: z.literal(1),
    id: IdentifierSchema,
    runId: z.string().min(1).max(256),
    comparisonId: IdentifierSchema,
    comparisonContentSha: Sha256Schema,
    baseSha: GitObjectIdSchema,
    headSha: GitObjectIdSchema,
    behaviorReviewId: IdentifierSchema.nullable(),
    verdict: ReviewFeedbackVerdictSchema,
    correction: TextSchema.nullable(),
    comment: TextSchema.nullable(),
    createdAt: z.string().datetime({ offset: true }),
  })
  .strict();

export const ReviewFeedbackSubmissionSchema = z
  .object({
    schemaVersion: z.literal(1),
    comparisonId: IdentifierSchema,
    comparisonContentSha: Sha256Schema,
    baseSha: GitObjectIdSchema,
    headSha: GitObjectIdSchema,
    behaviorReviewId: IdentifierSchema.nullable().optional(),
    verdict: ReviewFeedbackVerdictSchema,
    correction: TextSchema.nullable().optional(),
    comment: TextSchema.nullable().optional(),
  })
  .strict();

export const ReviewFeedbackEnvelopeSchema = z
  .object({
    schemaVersion: z.literal(1),
    runId: z.string().min(1).max(256),
    comparisonId: IdentifierSchema,
    comparisonContentSha: Sha256Schema,
    baseSha: GitObjectIdSchema,
    headSha: GitObjectIdSchema,
    feedback: z.array(ReviewFeedbackSchema),
  })
  .strict()
  .superRefine((envelope, context) => {
    envelope.feedback.forEach((item, index) => {
      if (
        item.runId !== envelope.runId ||
        item.comparisonId !== envelope.comparisonId ||
        item.comparisonContentSha !== envelope.comparisonContentSha ||
        item.baseSha !== envelope.baseSha ||
        item.headSha !== envelope.headSha
      ) {
        context.addIssue({
          code: z.ZodIssueCode.custom,
          message: "feedback identity must match its comparison envelope",
          path: ["feedback", index],
        });
      }
    });
  });

export const HealthSchema = z
  .object({
    status: z.string().default("unknown"),
    packages: z.record(z.string(), z.string()).default({}),
    config: z
      .object({
        max_behavior_candidates: z.number().optional(),
        max_behavior_prompt_chars: z.number().optional(),
      })
      .passthrough()
      .optional(),
  })
  .passthrough();

// A step reports two independent statuses: the engine's (did the callable return?)
// and the artifact's (did the work succeed?). Typing only the former let a step
// carrying a failed artifact render as a plain success.
export const ARTIFACT_FAILURE_STATUSES = ["partial", "failed"] as const;

// Kept as a plain string rather than an enum: an unrecognized artifact status must
// degrade this one step's badge, not fail the whole run payload in `request`.
export const PipelineStepPayloadSchema = z
  .object({
    output: z.object({ status: OptionalStringSchema }).passthrough().optional(),
  })
  .passthrough();

export const PipelineStepSchema = z
  .object({
    step: z.union([z.number(), z.string()]),
    name: OptionalStringSchema,
    status: z.string().default("pending"),
    started_at: OptionalStringSchema,
    ended_at: OptionalStringSchema,
    payload: PipelineStepPayloadSchema.optional(),
    completed_at: OptionalStringSchema,
  })
  .passthrough();

export const CitationSchema = z
  .object({
    path: z.string(),
    line: z.number(),
    quote: z.string(),
    status: z.string().default("unchecked"),
    cited_line: z.number().nullable().optional(),
    precedent: z.boolean().nullable().optional(),
  })
  .passthrough();

export const FindingSchema = z
  .object({
    id: IdSchema.optional(),
    category: z.string().default("Finding"),
    severity: z.string().default("info"),
    file: OptionalStringSchema,
    lines: z.tuple([z.number(), z.number()]).nullable().optional(),
    body: OptionalStringSchema,
    explanation: OptionalStringSchema,
    summary: OptionalStringSchema,
    evidence: z.array(CitationSchema).nullable().optional(),
    reproduction: OptionalStringSchema,
    description: OptionalStringSchema,
    anchor: OptionalStringSchema,
    unverified: z.array(z.string()).nullable().optional(),
    confidence: OptionalScalarSchema,
    suggested_question: OptionalStringSchema,
    suggested_change: OptionalStringSchema,
    title: OptionalStringSchema,
    message: OptionalStringSchema,
    path: OptionalStringSchema,
    line: z.number().nullable().optional(),
  })
  .passthrough();

export const WithheldFindingSchema = z
  .object({ reason: z.string(), finding: FindingSchema })
  .passthrough();

export type WithheldFinding = z.infer<typeof WithheldFindingSchema>;

const RunMetadataSchema = z
  .object({
    pull_request_id: OptionalScalarSchema,
    repository: OptionalStringSchema,
    title: OptionalStringSchema,
    author: OptionalStringSchema,
    source_branch: OptionalStringSchema,
    target_branch: OptionalStringSchema,
    source_revision: GitObjectIdSchema.nullable().optional(),
    target_revision: GitObjectIdSchema.nullable().optional(),
  })
  .passthrough();

export const RunSchema = z
  .object({
    id: IdSchema,
    pr_url: OptionalStringSchema,
    status: z.string().default("unknown"),
    recoverable: z.boolean().default(false),
    created_at: OptionalStringSchema,
    updated_at: OptionalStringSchema,
    tokens_in: OptionalScalarSchema,
    tokens_out: OptionalScalarSchema,
    cache_read_tokens: OptionalScalarSchema,
    cache_write_tokens: OptionalScalarSchema,
    cost: OptionalScalarSchema,
    cost_source: OptionalStringSchema,
    steps: z.array(PipelineStepSchema).nullable().optional(),
    findings: z.array(FindingSchema).nullable().optional(),
    pipeline: z.array(PipelineStepSchema).nullable().optional(),
    metadata: RunMetadataSchema.nullable().optional(),
    behavior_comparison: BehaviorComparisonSummarySchema.nullable().optional(),
  })
  .passthrough();

export const ReviewProfileListSchema = z
  .object({
    profiles: z.array(
      z
        .object({
          name: z.string(),
          description: z.string().nullable().optional(),
          match: z.array(z.string()).default([]),
          extends: z.string().nullable().optional(),
          depth: z.string().nullable().optional(),
        })
        .passthrough(),
    ),
    error: z.string().nullable().optional(),
  })
  .passthrough();

export const ReviewProfileSummarySchema = z
  .object({
    name: z.string(),
    sha: z.string(),
    sources: z.array(z.string()).default([]),
    depth: z.string().nullable().optional(),
    repo_file: z.string().optional(),
  })
  .passthrough();

export type ReviewProfileSummary = z.infer<typeof ReviewProfileSummarySchema>;

export const RunPayloadSchema = z.union([
  RunSchema,
  z.object({ run: RunSchema }).passthrough().transform(({ run }) => run),
]);

export const RunListSchema = z.union([
  z.array(RunSchema),
  z.object({ runs: z.array(RunSchema) }).passthrough().transform(({ runs }) => runs),
  z.object({ items: z.array(RunSchema) }).passthrough().transform(({ items }) => items),
]);

export const EventSchema = z
  .object({
    id: IdSchema.optional(),
    seq: z.number(),
    type: z.string().optional(),
    event_type: z.string().optional(),
    message: z.string().optional(),
    created_at: z.string().optional(),
    timestamp: z.string().optional(),
    data: z.record(z.string(), z.unknown()).optional(),
    payload: z.record(z.string(), z.unknown()).optional(),
  })
  .passthrough();

export const EventListSchema = z.union([
  z.array(EventSchema),
  z.object({ events: z.array(EventSchema) }).passthrough().transform(({ events }) => events),
  z.object({ items: z.array(EventSchema) }).passthrough().transform(({ items }) => items),
]);

export const AttentionSchema = z
  .object({
    request_id: IdSchema.optional(),
    run_id: IdSchema.optional(),
    status: z.string().default("pending"),
    reason: OptionalStringSchema,
    rationale: OptionalStringSchema,
    requested_at: OptionalStringSchema,
    id: IdSchema.optional(),
    type: OptionalStringSchema,
    message: OptionalStringSchema,
    created_at: OptionalStringSchema,
    context: z.record(z.string(), z.unknown()).nullable().optional(),
  })
  .passthrough();

export const AttentionListSchema = z.union([
  z.array(AttentionSchema),
  z
    .object({ requests: z.array(AttentionSchema) })
    .passthrough()
    .transform(({ requests }) => requests),
  z.object({ items: z.array(AttentionSchema) }).passthrough().transform(({ items }) => items),
]);

export const CostItemSchema = z
  .object({
    run_id: IdSchema.optional(),
    step: OptionalScalarSchema,
    skill: OptionalStringSchema,
    input_tokens: OptionalScalarSchema,
    output_tokens: OptionalScalarSchema,
    cache_read_tokens: OptionalScalarSchema,
    cache_write_tokens: OptionalScalarSchema,
    total_tokens: OptionalScalarSchema,
    cost_usd: OptionalScalarSchema,
    cost_source: OptionalStringSchema,
    model: OptionalStringSchema,
    provider: OptionalStringSchema,
    amount_usd: OptionalScalarSchema,
    created_at: OptionalStringSchema,
  })
  .passthrough();

const CostObjectSchema = z
  .object({
    rows: z.array(CostItemSchema).nullable().optional(),
    total_usd: OptionalScalarSchema,
    costs: z.array(CostItemSchema).nullable().optional(),
    items: z.array(CostItemSchema).nullable().optional(),
    total_cost: OptionalScalarSchema,
  })
  .passthrough()
  .transform((value) => ({
    rows: value.rows ?? value.costs ?? value.items ?? [],
    totalUsd: value.total_usd ?? value.total_cost,
  }));

export const CostPayloadSchema = z.union([
  z.array(CostItemSchema).transform((rows) => ({ rows, totalUsd: undefined })),
  CostObjectSchema,
]);

// --- Verification: four separate status layers, exact targets, no coverage ---

export const CheckStatusSchema = z.enum([
  "queued",
  "running",
  "passed",
  "failed",
  "unsupported",
  "incomplete",
  "infrastructure_error",
  "policy_denied",
  "cancelled",
]);
export const ClaimSupportStatusSchema = z.enum(["supported", "contradicted", "inconclusive"]);
export const GateStatusSchema = z.enum([
  "requirements_satisfied",
  "blocked",
  "inconclusive",
  "policy_denied",
]);
export const CheckKindSchema = z.enum(["reproduction", "regression", "static", "generic"]);
export const ClaimKindSchema = z.enum(["defect", "conformance"]);
const VerificationTargetKindSchema = z.enum([
  "behavior",
  "step",
  "decision_branch",
  "loop",
  "outcome",
  "general",
]);
const RationaleCodeSchema = z.string().regex(/^[a-z][a-z0-9_]{0,63}$/);
const ImageDigestSchema = z.string().regex(/^sha256:[0-9a-f]{64}$/);

export const VerificationTargetSchema = z
  .object({
    kind: VerificationTargetKindSchema,
    behaviorId: IdentifierSchema.nullable(),
    behaviorRevision: Sha256Schema.nullable(),
    stepId: IdentifierSchema.nullable(),
    branch: z.enum(["yes", "no"]).nullable(),
  })
  .strict()
  .superRefine((target, context) => {
    const issue = (message: string, path: string[]) =>
      context.addIssue({ code: z.ZodIssueCode.custom, message, path });
    const bound = target.behaviorId !== null && target.behaviorRevision !== null;
    if ((target.behaviorId === null) !== (target.behaviorRevision === null)) {
      issue("behaviorId and behaviorRevision must be given together", ["behaviorRevision"]);
    }
    if (target.kind !== "general" && !bound) issue("target requires a behavior revision", ["kind"]);
    const needsStep = ["step", "loop", "outcome", "decision_branch"].includes(target.kind);
    if (needsStep && target.stepId === null) issue("target requires a step ID", ["stepId"]);
    if (!needsStep && target.stepId !== null) issue("target cannot carry a step ID", ["stepId"]);
    if ((target.kind === "decision_branch") !== (target.branch !== null)) {
      issue("only decision_branch targets carry a branch", ["branch"]);
    }
  });

export const EnvironmentIdentitySchema = z
  .object({
    adapter: IdentifierSchema,
    platform: IdentifierSchema,
    imageDigest: ImageDigestSchema,
    toolchainVersion: LabelSchema,
    networkMode: z.literal("none"),
    digest: Sha256Schema,
  })
  .strict();

/** Safe evidence summary: identities, statuses, digests, and markers only. */
export const VerificationEvidenceSummarySchema = z
  .object({
    schemaVersion: z.literal(1),
    evidenceId: IdentifierSchema,
    requestId: IdentifierSchema,
    requestDigest: Sha256Schema,
    checkId: IdentifierSchema,
    templateId: IdentifierSchema,
    templateVersion: z.number().int().positive(),
    checkKind: CheckKindSchema,
    evidenceKind: z.enum(["exit_code", "junit_xml", "json"]),
    attemptId: IdentifierSchema,
    attemptNumber: z.number().int().positive(),
    environment: EnvironmentIdentitySchema,
    profileDigest: Sha256Schema,
    policyDigest: Sha256Schema,
    status: CheckStatusSchema,
    rationaleCodes: z.array(RationaleCodeSchema),
    missing: z.boolean(),
    truncated: z.boolean(),
    stdoutTruncated: z.boolean(),
    stderrTruncated: z.boolean(),
    claimIds: z.array(IdentifierSchema),
    requirementIds: z.array(IdentifierSchema),
    target: VerificationTargetSchema.nullable(),
    digest: Sha256Schema,
  })
  .strict();

export const ClaimCitationSchema = z
  .object({
    origin: z.enum(["review_finding", "behavior_change"]),
    originId: IdentifierSchema,
    comparisonId: IdentifierSchema.nullable(),
    comparisonContentSha: Sha256Schema.nullable(),
    reviewResultSha: Sha256Schema.nullable(),
    file: z.string().min(1).max(1_024).nullable(),
    startLine: z.number().int().positive().nullable(),
    endLine: z.number().int().positive().nullable(),
  })
  .strict();

export const EvidenceContributionSchema = z
  .object({
    evidenceId: IdentifierSchema,
    checkId: IdentifierSchema,
    checkKind: CheckKindSchema,
    checkStatus: CheckStatusSchema,
    contribution: z.enum(["supports", "contradicts", "inconclusive"]),
  })
  .strict();

export const ClaimSupportAssessmentSchema = z
  .object({
    schemaVersion: z.literal(1),
    assessmentId: IdentifierSchema,
    requestId: IdentifierSchema,
    requestDigest: Sha256Schema,
    claimId: IdentifierSchema,
    claimKind: ClaimKindSchema,
    severity: z.enum(["info", "low", "medium", "high", "critical"]).nullable(),
    citation: ClaimCitationSchema,
    target: VerificationTargetSchema.nullable(),
    status: ClaimSupportStatusSchema,
    rationaleCodes: z.array(RationaleCodeSchema),
    evidence: z.array(EvidenceContributionSchema),
    policyDigest: Sha256Schema,
    authority: z.literal("evidence_only"),
    digest: Sha256Schema,
  })
  .strict();

export const GateScopeSchema = z
  .object({
    kind: z.enum(["protected_requirement", "publication"]),
    requirementId: IdentifierSchema.nullable(),
  })
  .strict()
  .superRefine((scope, context) => {
    if ((scope.kind === "protected_requirement") !== (scope.requirementId !== null)) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "protected_requirement scopes name exactly one requirement",
        path: ["requirementId"],
      });
    }
  });

export const CheckGateDecisionSchema = z
  .object({
    schemaVersion: z.literal(1),
    decisionId: IdentifierSchema,
    requestId: IdentifierSchema,
    requestDigest: Sha256Schema,
    scope: GateScopeSchema,
    status: GateStatusSchema,
    rationaleCodes: z.array(RationaleCodeSchema),
    evidenceIds: z.array(IdentifierSchema),
    assessmentIds: z.array(IdentifierSchema),
    dependentDecisionIds: z.array(IdentifierSchema),
    policyId: IdentifierSchema,
    policyVersion: z.number().int().positive(),
    policyDigest: Sha256Schema,
    profileDigest: Sha256Schema,
    authority: z.literal("protected_machine_gate"),
    digest: Sha256Schema,
  })
  .strict();

export const HumanReviewDecisionRefSchema = z
  .object({
    runId: z.string().min(1).max(256),
    requestId: IdentifierSchema,
    attentionRequestId: z.string().min(1).max(256),
    decision: z.enum(["resume", "adjust", "abort"]),
  })
  .strict();

const EvidenceMarkerSchema = z
  .object({
    evidenceId: IdentifierSchema,
    checkId: IdentifierSchema,
    templateId: IdentifierSchema,
    checkKind: CheckKindSchema,
    status: CheckStatusSchema,
    missing: z.boolean(),
    truncated: z.boolean(),
    digest: Sha256Schema,
  })
  .strict();
const AssessmentMarkerSchema = z
  .object({
    assessmentId: IdentifierSchema,
    claimId: IdentifierSchema,
    claimKind: ClaimKindSchema,
    status: ClaimSupportStatusSchema,
    digest: Sha256Schema,
  })
  .strict();
const GateMarkerSchema = z
  .object({
    decisionId: IdentifierSchema,
    scopeKey: z.string().min(1).max(256),
    status: GateStatusSchema,
    digest: Sha256Schema,
  })
  .strict();
const TargetMarkerSchema = z
  .object({
    target: VerificationTargetSchema,
    evidence: z.array(EvidenceMarkerSchema),
    assessments: z.array(AssessmentMarkerSchema),
  })
  .strict()
  .refine((marker) => marker.evidence.length + marker.assessments.length > 0, {
    message: "a target marker requires at least one record",
  });
const CountPairs = <T extends z.ZodTypeAny>(status: T) => z.array(z.tuple([status, CountSchema]));

export const VerificationOverlaySchema = z
  .object({
    format: z.literal("verification_overlay_v1"),
    behaviorId: IdentifierSchema,
    behaviorRevision: Sha256Schema,
    requestId: IdentifierSchema.nullable(),
    markers: z.array(TargetMarkerSchema),
    gates: z.array(GateMarkerSchema),
    humanDecision: HumanReviewDecisionRefSchema.nullable(),
    summary: z
      .object({
        checkStatuses: CountPairs(CheckStatusSchema),
        claimStatuses: CountPairs(ClaimSupportStatusSchema),
        gateStatuses: CountPairs(GateStatusSchema),
        missingEvidence: CountSchema,
        truncatedEvidence: CountSchema,
        groundedTargets: CountSchema,
        generalRecords: CountSchema,
      })
      .strict(),
    authority: z.literal("evidence_only"),
  })
  .strict()
  .superRefine((overlay, context) => {
    overlay.markers.forEach((marker, index) => {
      if (
        marker.target.behaviorId !== overlay.behaviorId ||
        marker.target.behaviorRevision !== overlay.behaviorRevision
      ) {
        context.addIssue({
          code: z.ZodIssueCode.custom,
          message: "overlay marker is bound to another behavior revision",
          path: ["markers", index, "target"],
        });
      }
    });
  });

export const VerificationTextProjectionSchema = z
  .object({
    format: z.literal("drakon_verification_text_v1"),
    text: z.string(),
  })
  .strict();

// --- Verification API views (VK9): exact stored records as served by the run endpoints ---
// Nothing here is aggregated; every layer keeps its own status vocabulary and identity.

export const VerificationViewStateSchema = z.enum([
  "disabled",
  "skipped",
  "pending",
  "unsupported",
  "infrastructure_error",
  "available",
  "not_verified",
]);
export const VerificationModeSchema = z.enum(["disabled", "shadow", "blocking"]);
export const GateEffectSchema = z.enum(["none", "shadow", "blocking"]);
export const AttemptStatusSchema = z.enum([
  "queued",
  "running",
  "completed",
  "cancelled",
  "infrastructure_error",
  "interrupted",
]);
export const SeveritySchema = z.enum(["info", "low", "medium", "high", "critical"]);
const ArtifactClassificationSchema = z.enum([
  "revision_archive",
  "command_stdout",
  "command_stderr",
  "report",
  "derived_evidence",
]);
const IsoTimestampSchema = z.string().min(1).max(64);

/** Content-addressed artifact reference; never a filesystem path or storage handle. */
export const ArtifactRefViewSchema = z
  .object({
    digest: Sha256Schema,
    sizeBytes: CountSchema,
    mediaType: z.string().min(1).max(255),
    classification: ArtifactClassificationSchema,
  })
  .strict();

const EnvironmentSpecSchema = z
  .object({
    adapter: IdentifierSchema,
    platform: IdentifierSchema,
    imageDigest: ImageDigestSchema,
    toolchainVersion: LabelSchema,
    networkMode: z.literal("none"),
  })
  .strict();

const ResourceLimitsSchema = z
  .object({
    wallTimeSeconds: z.number().int().positive(),
    cpuSeconds: z.number().int().positive(),
    memoryBytes: z.number().int().positive(),
    maxPids: z.number().int().positive(),
    writableBytes: z.number().int().positive(),
    outputBytes: z.number().int().positive(),
    maxArtifactCount: CountSchema,
    maxArtifactBytes: CountSchema,
  })
  .strict();

const SourceRevisionViewSchema = z
  .object({
    repository: LabelSchema,
    baseSha: GitObjectIdSchema,
    headSha: GitObjectIdSchema,
    revisionArtifact: ArtifactRefViewSchema.nullable(),
  })
  .strict()
  .refine((source) => source.baseSha !== source.headSha, { message: "base and head must differ" });

export const ProcessSummarySchema = z
  .object({
    status: z.enum(["exited", "signaled", "timed_out", "limit_exceeded", "not_started"]),
    exitCode: z.number().int().nullable(),
    signal: z.number().int().positive().nullable(),
    durationMs: CountSchema,
    limitExceeded: z
      .enum(["wall_time", "cpu", "memory", "pids", "writable", "output", "artifacts"])
      .nullable(),
  })
  .strict();

export const ReportSummaryViewSchema = z
  .object({
    kind: z.enum(["junit_xml", "json"]),
    path: z.string().min(1).max(1_024),
    state: z.enum(["present", "missing", "oversized", "truncated", "unreadable"]),
    parseStatus: z.enum(["parsed", "parse_failed", "not_parsed"]),
    parseErrorCode: IdentifierSchema.nullable(),
    tests: CountSchema,
    failures: CountSchema,
    errors: CountSchema,
    skipped: CountSchema,
    failureNames: z.array(LabelSchema).max(50),
    failureNamesTruncated: z.boolean(),
    artifact: ArtifactRefViewSchema.nullable(),
  })
  .strict()
  .refine((report) => report.failures + report.errors + report.skipped <= report.tests, {
    message: "report counts exceed the test count",
  });

/** Full evidence record as served; retained bytes are only reachable via the stream endpoint. */
export const VerificationEvidenceViewSchema = VerificationEvidenceSummarySchema.extend({
  process: ProcessSummarySchema.nullable(),
  reports: z.array(ReportSummaryViewSchema),
  stdout: ArtifactRefViewSchema.nullable(),
  stderr: ArtifactRefViewSchema.nullable(),
  source: SourceRevisionViewSchema,
  recordedAt: IsoTimestampSchema,
})
  .strict()
  .superRefine((evidence, context) => {
    const issue = (message: string, path: string[]) =>
      context.addIssue({ code: z.ZodIssueCode.custom, message, path });
    if (["passed", "failed"].includes(evidence.status) && evidence.process === null) {
      issue("passed or failed evidence requires a process summary", ["process"]);
    }
    if (["policy_denied", "unsupported"].includes(evidence.status) && evidence.process !== null) {
      issue("policy-denied or unsupported evidence cannot carry a process summary", ["process"]);
    }
    if (evidence.stdout && evidence.stdout.classification !== "command_stdout") {
      issue("stdout artifact must be command_stdout", ["stdout"]);
    }
    if (evidence.stderr && evidence.stderr.classification !== "command_stderr") {
      issue("stderr artifact must be command_stderr", ["stderr"]);
    }
  });

export const ClaimSupportAssessmentViewSchema = ClaimSupportAssessmentSchema.extend({
  attemptId: IdentifierSchema.nullable(),
  recordedAt: IsoTimestampSchema,
}).strict();

export const CheckGateDecisionViewSchema = CheckGateDecisionSchema.extend({
  attemptId: IdentifierSchema.nullable(),
  recordedAt: IsoTimestampSchema,
}).strict();

export const VerificationAttemptViewSchema = z
  .object({
    attemptId: IdentifierSchema,
    requestId: IdentifierSchema,
    runSpecDigest: Sha256Schema,
    attemptNumber: z.number().int().positive(),
    environment: EnvironmentIdentitySchema,
    createdAt: IsoTimestampSchema,
    updatedAt: IsoTimestampSchema,
    status: AttemptStatusSchema,
    cancellationRequested: z.boolean(),
    failureCode: IdentifierSchema.nullable(),
    planDigest: Sha256Schema,
    isTerminal: z.boolean(),
  })
  .strict()
  .refine(
    (attempt) =>
      attempt.isTerminal ===
      ["completed", "cancelled", "infrastructure_error", "interrupted"].includes(attempt.status),
    { message: "isTerminal must agree with the attempt status" },
  );

const CheckParameterSchema = z
  .object({
    name: IdentifierSchema,
    value: z.union([z.string().min(1).max(4_096), z.number().int(), z.boolean()]),
  })
  .strict();
const CheckProposalSchema = z
  .object({ templateId: IdentifierSchema, parameters: z.array(CheckParameterSchema).max(16) })
  .strict();

export const VerificationClaimViewSchema = z
  .object({
    claimId: IdentifierSchema,
    kind: ClaimKindSchema,
    statement: TextSchema,
    citation: ClaimCitationSchema,
    severity: SeveritySchema.nullable(),
    target: VerificationTargetSchema.nullable(),
    proposedChecks: z.array(CheckProposalSchema).max(8),
  })
  .strict();

export const VerificationRequestViewSchema = z
  .object({
    schemaVersion: z.literal(1),
    requestId: IdentifierSchema,
    requestDigest: Sha256Schema,
    runId: z.string().min(1).max(256),
    source: SourceRevisionViewSchema,
    comparisonId: IdentifierSchema.nullable(),
    comparisonContentSha: Sha256Schema.nullable(),
    claims: z.array(VerificationClaimViewSchema).max(64),
    profileId: IdentifierSchema,
    profileVersion: z.number().int().positive(),
    profileDigest: Sha256Schema,
    policyId: IdentifierSchema,
    policyVersion: z.number().int().positive(),
    policyDigest: Sha256Schema,
    environment: EnvironmentSpecSchema,
    limits: ResourceLimitsSchema,
    deadline: IsoTimestampSchema,
    attempts: z.array(VerificationAttemptViewSchema),
    evidence: z.array(VerificationEvidenceViewSchema),
    assessments: z.array(ClaimSupportAssessmentViewSchema),
    decisions: z.array(CheckGateDecisionViewSchema),
    selectedDecisions: z.record(z.string().min(1).max(256), IdentifierSchema),
    latestAttemptNumber: CountSchema,
    stale: z.boolean(),
  })
  .strict()
  .superRefine((request, context) => {
    const issue = (message: string, path: (string | number)[]) =>
      context.addIssue({ code: z.ZodIssueCode.custom, message, path });
    const decisionIds = new Set(request.decisions.map((decision) => decision.decisionId));
    for (const [scope, decisionId] of Object.entries(request.selectedDecisions)) {
      if (!decisionIds.has(decisionId)) issue("selected decision is not recorded", ["selectedDecisions", scope]);
    }
    request.evidence.forEach((evidence, index) => {
      if (evidence.requestId !== request.requestId) issue("evidence belongs to another request", ["evidence", index]);
    });
    request.decisions.forEach((decision, index) => {
      if (decision.requestId !== request.requestId) issue("decision belongs to another request", ["decisions", index]);
    });
  });

/** Step-6 output summary; snake_case because it is copied from the persisted step event. */
export const VerificationStepOutputSchema = z
  .object({
    status: z.string().min(1).max(64),
    gate_effect: GateEffectSchema,
    request_id: IdentifierSchema.nullable().optional(),
    attempt_id: IdentifierSchema.nullable().optional(),
    claim_assessments: z.record(z.string().min(1), ClaimSupportStatusSchema),
    gate_decisions: z.record(z.string().min(1), GateStatusSchema),
    selected_gate_decisions: z.record(z.string().min(1), GateStatusSchema),
    check_status_counts: z.partialRecord(CheckStatusSchema, CountSchema),
    blocked_scopes: z.array(z.string().min(1).max(256)),
    authority: z.literal("evidence_only"),
  })
  .strict();

const CommandProvenanceSchema = z
  .object({
    commandId: IdentifierSchema,
    commandType: z.enum([
      "insert_step",
      "remove_step",
      "move_step",
      "update_step",
      "replace_decision_branch",
      "replace_behavior",
    ]),
    target: VerificationTargetSchema,
    evidence: z.array(SourceRefSchema),
    reason: NullableTextSchema,
  })
  .strict();

export const BehaviorChangeProvenanceSchema = z
  .object({
    schemaVersion: z.literal(1),
    comparisonId: IdentifierSchema,
    comparisonContentSha: Sha256Schema,
    itemId: IdentifierSchema,
    behaviorId: IdentifierSchema,
    baseRevision: Sha256Schema.nullable(),
    targetRevision: Sha256Schema.nullable(),
    commands: z.array(CommandProvenanceSchema),
    replacementUsed: z.boolean(),
    comparability: z.enum(["exact", "lowered"]),
    requestId: IdentifierSchema.nullable(),
    evidenceIds: z.array(IdentifierSchema),
    assessmentIds: z.array(IdentifierSchema),
    gateDecisionIds: z.array(IdentifierSchema),
    digest: Sha256Schema,
  })
  .strict()
  .refine((item) => item.comparability === (item.replacementUsed ? "lowered" : "exact"), {
    message: "comparability must reflect replacement use",
  });

/** An overlay bound to one comparison item; the overlay itself is the VK3 contract. */
export const VerificationOverlayViewSchema = z
  .object({ requestId: IdentifierSchema, itemId: IdentifierSchema })
  .passthrough()
  .transform((value, context) => {
    // The overlay carries its own (identical) requestId; only itemId is view-level.
    const { itemId, ...rest } = value;
    const overlay = VerificationOverlaySchema.safeParse(rest);
    if (!overlay.success) {
      for (const issue of overlay.error.issues) {
        context.addIssue({ code: "custom", message: issue.message, path: issue.path });
      }
      return z.NEVER;
    }
    if (overlay.data.requestId !== value.requestId) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: "overlay request does not match the view request",
        path: ["requestId"],
      });
      return z.NEVER;
    }
    return { requestId: value.requestId, itemId, overlay: overlay.data };
  });

export const VerificationTextProjectionViewSchema = z
  .object({
    requestId: IdentifierSchema,
    itemId: IdentifierSchema,
    behaviorId: IdentifierSchema,
    behaviorRevision: Sha256Schema,
    format: z.literal("drakon_verification_text_v1"),
    content: z.string(),
  })
  .strict();

export const VerificationViewSchema = z
  .object({
    runId: z.string().min(1).max(256),
    state: VerificationViewStateSchema,
    mode: VerificationModeSchema,
    gateEffect: GateEffectSchema,
    authority: z.literal("evidence_only"),
    sandboxReady: z.boolean(),
    sandboxUnavailabilityReason: z.string().min(1).max(1_000).nullable(),
    graphicalDrakonEnabled: z.boolean(),
    stepStatus: z.string().min(1).max(64).nullable(),
    stepOutput: VerificationStepOutputSchema,
    requests: z.array(VerificationRequestViewSchema),
    provenance: z.array(BehaviorChangeProvenanceSchema),
    humanDecision: HumanReviewDecisionRefSchema.nullable(),
    overlays: z.array(VerificationOverlayViewSchema),
    textProjections: z.array(VerificationTextProjectionViewSchema),
    decisionDigest: Sha256Schema.nullable(),
  })
  .strict()
  .superRefine((view, context) => {
    const issue = (message: string, path: string[]) =>
      context.addIssue({ code: z.ZodIssueCode.custom, message, path });
    if (view.state === "available" && view.requests.length === 0) issue("available requires records", ["requests"]);
    if (view.state === "disabled" && view.requests.length > 0) issue("disabled cannot carry records", ["requests"]);
    if (view.mode === "disabled" && view.gateEffect !== "none") issue("disabled mode has no gate effect", ["gateEffect"]);
    if (view.mode === "shadow" && view.gateEffect === "blocking") issue("shadow mode cannot block", ["gateEffect"]);
    if (view.requests.length > 0 && view.decisionDigest === null) issue("records require a decision digest", ["decisionDigest"]);
  });

export const VerificationEvidenceStreamSchema = z
  .object({
    evidenceId: IdentifierSchema,
    stream: z.enum(["stdout", "stderr", "report"]),
    state: z.enum(["available", "missing", "integrity_error"]),
    content: z.string(),
    truncated: z.boolean(),
    viewBytes: CountSchema.optional(),
    artifact: ArtifactRefViewSchema.nullable(),
  })
  .strict();

export const VerificationTextResponseSchema = z
  .object({
    runId: z.string().min(1).max(256),
    state: VerificationViewStateSchema,
    decisionDigest: Sha256Schema.nullable(),
    textProjections: z.array(VerificationTextProjectionViewSchema),
    authority: z.literal("evidence_only"),
  })
  .strict();

export const VerificationCancelResponseSchema = z
  .object({
    runId: z.string().min(1).max(256),
    cancelled: z.array(IdentifierSchema),
    already_requested: z.array(IdentifierSchema),
  })
  .strict();

export const HealthVerificationSchema = z
  .object({
    mode: VerificationModeSchema,
    sandbox_ready: z.boolean(),
    unavailability_reason: z.string().nullable(),
    blocking_repositories: z.array(z.string()),
    profile: z.object({ id: IdentifierSchema, version: z.number().int().positive(), digest: Sha256Schema }).strict().nullable(),
    policy: z.object({ id: IdentifierSchema, version: z.number().int().positive(), digest: Sha256Schema }).strict().nullable(),
    image_digest: ImageDigestSchema.nullable(),
    graphical_drakon_enabled: z.boolean(),
    authority: z.literal("evidence_only"),
  })
  .strict();

export const HealthWithVerificationSchema = HealthSchema.extend({
  verification: HealthVerificationSchema.optional(),
}).passthrough();

export type VerificationViewState = z.infer<typeof VerificationViewStateSchema>;
export type VerificationMode = z.infer<typeof VerificationModeSchema>;
export type GateEffect = z.infer<typeof GateEffectSchema>;
export type AttemptStatus = z.infer<typeof AttemptStatusSchema>;
export type ArtifactRefView = z.infer<typeof ArtifactRefViewSchema>;
export type ReportSummaryView = z.infer<typeof ReportSummaryViewSchema>;
export type VerificationEvidenceView = z.infer<typeof VerificationEvidenceViewSchema>;
export type ClaimSupportAssessmentView = z.infer<typeof ClaimSupportAssessmentViewSchema>;
export type CheckGateDecisionView = z.infer<typeof CheckGateDecisionViewSchema>;
export type VerificationAttemptView = z.infer<typeof VerificationAttemptViewSchema>;
export type VerificationClaimView = z.infer<typeof VerificationClaimViewSchema>;
export type VerificationRequestView = z.infer<typeof VerificationRequestViewSchema>;
export type VerificationStepOutput = z.infer<typeof VerificationStepOutputSchema>;
export type BehaviorChangeProvenance = z.infer<typeof BehaviorChangeProvenanceSchema>;
export type VerificationOverlayView = z.infer<typeof VerificationOverlayViewSchema>;
export type VerificationTextProjectionView = z.infer<typeof VerificationTextProjectionViewSchema>;
export type VerificationView = z.infer<typeof VerificationViewSchema>;
export type VerificationEvidenceStream = z.infer<typeof VerificationEvidenceStreamSchema>;
export type VerificationTextResponse = z.infer<typeof VerificationTextResponseSchema>;
export type VerificationCancelResponse = z.infer<typeof VerificationCancelResponseSchema>;
export type HealthVerification = z.infer<typeof HealthVerificationSchema>;

export type CheckStatus = z.infer<typeof CheckStatusSchema>;
export type ClaimSupportStatus = z.infer<typeof ClaimSupportStatusSchema>;
export type GateStatus = z.infer<typeof GateStatusSchema>;
export type VerificationTarget = z.infer<typeof VerificationTargetSchema>;
export type VerificationEvidenceSummary = z.infer<typeof VerificationEvidenceSummarySchema>;
export type ClaimSupportAssessment = z.infer<typeof ClaimSupportAssessmentSchema>;
export type CheckGateDecision = z.infer<typeof CheckGateDecisionSchema>;
export type HumanReviewDecisionRef = z.infer<typeof HumanReviewDecisionRefSchema>;
export type VerificationOverlay = z.infer<typeof VerificationOverlaySchema>;
export type VerificationTargetMarker = z.infer<typeof TargetMarkerSchema>;
export type VerificationEvidenceMarker = z.infer<typeof EvidenceMarkerSchema>;
export type VerificationAssessmentMarker = z.infer<typeof AssessmentMarkerSchema>;
export type VerificationGateMarker = z.infer<typeof GateMarkerSchema>;
export type VerificationTextProjection = z.infer<typeof VerificationTextProjectionSchema>;

export type BehaviorComparisonCounts = z.infer<typeof BehaviorComparisonCountsSchema>;
export type BehaviorComparisonSummary = z.infer<typeof BehaviorComparisonSummarySchema>;
export type BehaviorTextProjection = z.infer<typeof BehaviorTextProjectionSchema>;
export type SourceRef = z.infer<typeof SourceRefSchema>;
export type BehaviorStep = z.infer<typeof BehaviorStepSchema>;
export type BehaviorModel = z.infer<typeof BehaviorModelSchema>;
export type SequenceRef = z.infer<typeof SequenceRefSchema>;
export type FieldChange = z.infer<typeof FieldChangeSchema>;
export type SemanticChange = z.infer<typeof SemanticChangeSchema>;
export type SemanticDiff = z.infer<typeof SemanticDiffSchema>;
export type BehaviorComparisonItem = z.infer<typeof BehaviorComparisonItemSchema>;
export type BehaviorComparison = z.infer<typeof BehaviorComparisonSchema>;
export type BehaviorComparisonEnvelope = z.infer<typeof BehaviorComparisonEnvelopeSchema>;
export type ReviewFeedbackVerdict = z.infer<typeof ReviewFeedbackVerdictSchema>;
export type ReviewFeedback = z.infer<typeof ReviewFeedbackSchema>;
export type ReviewFeedbackSubmission = z.infer<typeof ReviewFeedbackSubmissionSchema>;
export type ReviewFeedbackEnvelope = z.infer<typeof ReviewFeedbackEnvelopeSchema>;
export type Health = z.infer<typeof HealthSchema>;
export type PipelineStep = z.infer<typeof PipelineStepSchema>;
export type Finding = z.infer<typeof FindingSchema>;
export type Run = z.infer<typeof RunSchema>;
export type RunEvent = z.infer<typeof EventSchema>;
export type AttentionRequest = z.infer<typeof AttentionSchema>;
export type CostItem = z.infer<typeof CostItemSchema>;
export type CostPayload = z.infer<typeof CostPayloadSchema>;
