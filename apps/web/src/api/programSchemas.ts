import { z } from "zod";
import { BehaviorCommandSchema } from "../editor/commands";
import { BehaviorModelSchema, SemanticDiffSchema } from "./schemas";

/**
 * Strict wire schemas for the persistent-program API (`/api/program`, `/api/projects/...`).
 * The web app consumes these; it never computes revisions, diffs, reconciliation outcomes,
 * or publication status itself.
 */

const Identifier = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/);
const Sha256 = z.string().regex(/^[0-9a-f]{64}$/);
const GitRevision = z.string().regex(/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/);
const Pointer = z.enum(["current", "desired"]);
const Code = z.string().regex(/^[a-z][a-z0-9_]{0,63}$/);

export const ProgramCapabilitiesSchema = z
  .object({
    graphicalEditorEnabled: z.boolean(),
    writesEnabled: z.boolean(),
    operatorConfigured: z.boolean(),
    publicationEnabled: z.boolean(),
    publishGrants: z.array(z.string()),
    textFormats: z.array(z.string()),
  })
  .strict();
export type ProgramCapabilities = z.infer<typeof ProgramCapabilitiesSchema>;

export const ActorRefSchema = z
  .object({ operatorId: Identifier, surface: z.enum(["drakon", "api", "cli"]) })
  .strict();

export const ProjectSchema = z
  .object({ schemaVersion: z.literal(1), projectId: Identifier, name: z.string().min(1).max(200) })
  .strict();
export type Project = z.infer<typeof ProjectSchema>;

export const RepositoryIdentitySchema = z
  .object({
    providerKind: z.enum(["github", "bitbucket_dc", "local_git"]),
    host: z.string().min(1).max(260),
    repositoryKey: z.string().min(3).max(260),
  })
  .strict();

export const AttachmentSchema = z
  .object({
    schemaVersion: z.literal(1),
    attachmentId: Identifier,
    projectId: Identifier,
    repository: RepositoryIdentitySchema,
    readGrantRef: z.string().nullable(),
    publishGrantRef: z.string().nullable(),
    publicationEnabled: z.boolean(),
    accessStatus: z.enum(["unverified", "verified", "access_lost"]),
  })
  .strict();
export type Attachment = z.infer<typeof AttachmentSchema>;

export const ProjectDetailSchema = z
  .object({
    project: ProjectSchema,
    attachments: z.array(AttachmentSchema),
    hiddenAttachments: z.number().int().nonnegative(),
  })
  .strict();

export const BehaviorPointerSchema = z
  .object({
    projectId: Identifier,
    projectBehaviorId: Identifier,
    kind: Pointer,
    revision: Sha256,
    version: z.number().int().positive(),
  })
  .strict();
export type BehaviorPointer = z.infer<typeof BehaviorPointerSchema>;

const BehaviorRefFields = {
  projectId: Identifier,
  projectBehaviorId: Identifier,
  attachmentId: Identifier,
  title: z.string().min(1).max(500),
  retired: z.boolean(),
};

export const BehaviorRefSchema = z.object(BehaviorRefFields).strict();

export const BehaviorSummarySchema = z
  .object({
    ...BehaviorRefFields,
    pointers: z
      .object({ current: BehaviorPointerSchema.nullable(), desired: BehaviorPointerSchema.nullable() })
      .strict(),
  })
  .strict();
export type BehaviorSummary = z.infer<typeof BehaviorSummarySchema>;

export const EvidenceReferenceSchema = z
  .object({
    kind: z.enum(["verification_evidence", "claim_assessment", "gate_decision", "change_provenance"]),
    recordId: Identifier,
    digest: Sha256,
    status: Code,
    availability: z.enum(["available", "withdrawn"]),
    runId: z.string().nullable(),
  })
  .strict();

export const RevisionRecordSchema = z
  .object({
    schemaVersion: z.literal(1),
    projectId: Identifier,
    projectBehaviorId: Identifier,
    behaviorRevision: Sha256,
    parentRevisions: z.array(Sha256).max(2),
    origin: z.enum(["promotion", "correction", "reconciliation", "migration_backfill"]),
    sourceGitRevision: GitRevision.nullable(),
    sourceComparisonSha: Sha256.nullable(),
    transactionId: Identifier.nullable(),
    promotionId: Identifier.nullable(),
    evidenceRefs: z.array(EvidenceReferenceSchema),
    actor: ActorRefSchema.nullable(),
    exceptional: z.boolean(),
    bodyDigest: Sha256,
    body: BehaviorModelSchema,
  })
  .strict();
export type RevisionRecord = z.infer<typeof RevisionRecordSchema>;

export const PointerMoveSchema = z
  .object({
    projectId: Identifier,
    projectBehaviorId: Identifier,
    kind: Pointer,
    expectedRevision: Sha256.nullable(),
    expectedVersion: z.number().int().nonnegative(),
    revision: Sha256,
    reason: z.enum(["promotion", "transaction", "explicit", "resolution"]),
    transactionId: Identifier.nullable(),
    promotionId: Identifier.nullable(),
    resolutionId: Identifier.nullable(),
    actor: ActorRefSchema.nullable(),
  })
  .strict();

export const TransactionRecordSchema = z
  .object({
    schemaVersion: z.literal(1),
    transactionId: Identifier,
    projectId: Identifier,
    projectBehaviorId: Identifier,
    baseRevision: Sha256,
    targetPointer: Pointer,
    origin: z.enum(["drakon", "api", "cli", "text", "analyzer", "reconciliation", "migration"]),
    actor: ActorRefSchema.nullable(),
    rationale: z.string().nullable(),
    exceptional: z.boolean(),
    commands: z.array(BehaviorCommandSchema),
  })
  .strict();

export const TransactionOutcomeSchema = z
  .object({
    schemaVersion: z.literal(1),
    transactionId: Identifier,
    transactionDigest: Sha256,
    projectBehaviorId: Identifier,
    targetPointer: Pointer,
    status: z.enum(["applied", "rejected", "valid"]),
    rejectionCode: Code.nullable(),
    rejectionDetail: z.string().max(200).nullable(),
    baseRevision: Sha256,
    resultingRevision: Sha256.nullable(),
    diff: SemanticDiffSchema.nullable(),
    pointerVersion: z.number().int().positive().nullable(),
    exceptional: z.boolean(),
  })
  .strict();
export type TransactionOutcome = z.infer<typeof TransactionOutcomeSchema>;

export const OutcomeEnvelopeSchema = z.object({ outcome: TransactionOutcomeSchema }).strict();

export const PromotionRecordSchema = z
  .object({
    schemaVersion: z.literal(1),
    promotionId: Identifier,
    projectId: Identifier,
    attachmentId: Identifier,
    runId: z.string().nullable(),
    runWithdrawn: z.boolean(),
    comparisonContentSha: Sha256,
    comparisonItemId: Identifier,
    comparisonStatus: z.enum(["complete", "partial"]),
    side: z.enum(["after", "before"]),
    targetPointer: Pointer,
    projectBehaviorId: Identifier,
    behaviorRevision: Sha256,
    parentRevision: Sha256.nullable(),
    sourceBehaviorId: Identifier,
    sourceBehaviorRevision: Sha256,
    resolutionId: Identifier.nullable(),
    createdBehavior: z.boolean(),
    coverageDigest: Sha256.nullable(),
    seeding: z.enum(["seeded", "unseeded", "seeding_failed"]),
    evidenceRefs: z.array(EvidenceReferenceSchema),
    actor: ActorRefSchema,
    rationale: z.string().nullable(),
  })
  .strict();

export const HistorySchema = z
  .object({
    behavior: BehaviorRefSchema,
    pointers: z.array(BehaviorPointerSchema.nullable()).length(2),
    revisions: z.array(RevisionRecordSchema),
    pointerMoves: z.array(PointerMoveSchema),
    transactions: z.array(
      z.object({ transaction: TransactionRecordSchema, outcome: TransactionOutcomeSchema }).strict(),
    ),
    promotions: z.array(PromotionRecordSchema),
  })
  .strict();
export type History = z.infer<typeof HistorySchema>;

export const CandidateSchema = z
  .object({
    candidateId: Identifier,
    kind: z.enum(["exact", "lineage", "rename", "split", "merge", "collision", "missing", "new"]),
    status: z.enum(["reconciled", "ambiguous", "resolved", "dismissed"]),
    persistent: z.array(z.object({ projectBehaviorId: Identifier, revision: Sha256 }).strict()),
    analyzed: z.array(
      z.object({ comparisonItemId: Identifier, behaviorId: Identifier, revision: Sha256 }).strict(),
    ),
    stepMatches: z.array(
      z.object({ persistentStepId: Identifier, analyzedStepId: Identifier }).strict(),
    ),
    rationaleCodes: z.array(Code).min(1),
    confidence: z.number().int().min(0).max(100),
    advisory: z.boolean(),
  })
  .strict();
export type Candidate = z.infer<typeof CandidateSchema>;

export const ReconciliationRunSchema = z
  .object({
    schemaVersion: z.literal(1),
    reconciliationId: Identifier,
    projectId: Identifier,
    attachmentId: Identifier,
    runId: z.string().nullable(),
    comparisonContentSha: Sha256,
    coverageDigest: Sha256.nullable(),
    candidates: z.array(CandidateSchema),
    candidateSetDigest: Sha256,
  })
  .strict();

export const ResolutionSchema = z
  .object({
    schemaVersion: z.literal(1),
    resolutionId: Identifier,
    reconciliationId: Identifier,
    candidateId: Identifier,
    decision: z.enum(["accept_candidate", "treat_as_new", "retire", "dismiss"]),
    actor: ActorRefSchema,
    rationale: z.string().nullable(),
    rationaleCodes: z.array(Code),
    transactionId: Identifier.nullable(),
    promotionId: Identifier.nullable(),
  })
  .strict();

export const ReconciliationViewSchema = z
  .object({
    reconciliation: ReconciliationRunSchema,
    candidates: z.array(CandidateSchema),
    resolutions: z.array(ResolutionSchema),
  })
  .strict();
export type ReconciliationView = z.infer<typeof ReconciliationViewSchema>;

export const ResolutionResponseSchema = z
  .object({ resolution: ResolutionSchema, promotion: PromotionRecordSchema.nullable() })
  .strict();

export const CoverageSummarySchema = z
  .object({
    partial: z.boolean(),
    requestedPaths: z.number().int().nonnegative(),
    collectedPaths: z.number().int().nonnegative(),
    omittedByReason: z.record(z.string(), z.number().int().nonnegative()),
    fileLimitReached: z.boolean(),
    providerTreeTruncated: z.boolean(),
    providerCompareTruncated: z.boolean(),
    unresolvedImports: z.number().int().nonnegative(),
  })
  .strict();
export type CoverageSummary = z.infer<typeof CoverageSummarySchema>;

export const SemanticComparisonSchema = z
  .object({
    schemaVersion: z.literal(1),
    comparisonId: Identifier,
    projectId: Identifier,
    projectBehaviorId: Identifier,
    kind: z.enum(["source_vs_current", "current_vs_desired", "source_vs_desired"]),
    leftRevision: Sha256.nullable(),
    rightRevision: Sha256.nullable(),
    diffAlgorithmVersion: z.string(),
    diff: SemanticDiffSchema,
    coverageDigest: Sha256.nullable(),
    ambiguityCandidateIds: z.array(Identifier),
    evidenceRefs: z.array(EvidenceReferenceSchema),
    // Present on API comparison responses: a path-free summary of the reviewed snapshot.
    coverage: CoverageSummarySchema.nullable().optional(),
  })
  .strict();
export type SemanticComparison = z.infer<typeof SemanticComparisonSchema>;

const PublicationTargetSchema = z
  .object({
    schemaVersion: z.literal(1),
    projectId: Identifier,
    attachmentId: Identifier,
    repository: RepositoryIdentitySchema,
    pullRequest: z.number().int().positive(),
    headRevision: GitRevision,
  })
  .strict();

export const PublicationPayloadSchema = z
  .object({
    schemaVersion: z.literal(1),
    artifactKind: z.enum(["comparison_report", "comparison_comment", "protected_requirements"]),
    templateVersion: z.string(),
    title: z.string().min(1).max(200),
    summary: z.string().min(1),
    body: z.string().min(1),
    conclusion: z.enum(["neutral", "success", "failure"]),
    truncated: z.boolean(),
  })
  .strict();

export const PublicationPlanSchema = z
  .object({
    target: PublicationTargetSchema.nullable(),
    comparisonSetId: z.string().nullable(),
    refusal: Code.nullable(),
    planDigest: Sha256,
    artifacts: z.array(
      z
        .object({
          artifactKind: PublicationPayloadSchema.shape.artifactKind,
          idempotencyKey: z.string(),
          payloadDigest: Sha256,
          payload: PublicationPayloadSchema,
        })
        .strict(),
    ),
  })
  .strict();
export type PublicationPlan = z.infer<typeof PublicationPlanSchema>;

export const PublicationRecordSchema = z
  .object({
    schemaVersion: z.literal(1),
    idempotencyKey: z.string(),
    projectId: Identifier,
    targetId: Identifier,
    target: PublicationTargetSchema,
    semanticComparisonId: z.string(),
    behaviorRevision: Sha256,
    artifactKind: PublicationPayloadSchema.shape.artifactKind,
    payloadDigest: Sha256,
    conclusion: z.enum(["neutral", "success", "failure"]),
    state: z.enum(["pending", "published", "superseded", "stale", "failed", "refused"]),
    refusal: Code.nullable(),
    providerObject: z
      .object({
        kind: z.enum(["comment", "check_run", "insights_report", "commit_status"]),
        objectId: z.string(),
      })
      .strict()
      .nullable(),
    supersededBy: z.string().nullable(),
  })
  .strict();
export type PublicationRecord = z.infer<typeof PublicationRecordSchema>;

export const PublicationRecordsSchema = z
  .object({ records: z.array(PublicationRecordSchema) })
  .strict();

export const UndoResponseSchema = z
  .object({
    transaction: z
      .object({
        transactionId: Identifier,
        baseRevision: Sha256,
        targetPointer: Pointer,
        commands: z.array(BehaviorCommandSchema).min(1),
        rationale: z.string().nullable(),
      })
      .strict(),
    exact: z.boolean(),
  })
  .strict();

export const ApiErrorDetailSchema = z
  .object({ detail: z.object({ code: Code }).strict() })
  .strict();
