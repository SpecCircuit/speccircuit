import { z } from "zod";
import { forbiddenKeysIn, TransactionSubmissionSchema, type TransactionSubmission } from "../editor/commands";
import {
  ApiErrorDetailSchema,
  BehaviorPointerSchema,
  BehaviorSummarySchema,
  HistorySchema,
  OutcomeEnvelopeSchema,
  ProgramCapabilitiesSchema,
  ProjectDetailSchema,
  ProjectSchema,
  PublicationPlanSchema,
  PublicationRecordSchema,
  PublicationRecordsSchema,
  ReconciliationViewSchema,
  ResolutionResponseSchema,
  RevisionRecordSchema,
  SemanticComparisonSchema,
  UndoResponseSchema,
  type TransactionOutcome,
} from "./programSchemas";

/**
 * Typed client for the persistent-program API. Requests from the editor carry
 * `X-SpecCircuit-Surface: drakon` so the server attributes writes to the DRAKON surface. Every
 * request body is checked for forbidden presentation keys before it leaves the browser.
 */

export type ProgramResult<T> =
  | { ok: true; data: T }
  | { ok: false; status: number; code: string; outcome?: TransactionOutcome };

const SURFACE_HEADERS = { "Content-Type": "application/json", "X-SpecCircuit-Surface": "drakon" };

export class PresentationLeakError extends Error {
  constructor(readonly paths: string[]) {
    super(`request body carries presentation state: ${paths.join(", ")}`);
    this.name = "PresentationLeakError";
  }
}

/** Throws if a request body would carry layout, viewport, selection, or renderer state. */
export function assertSemanticBody(body: unknown): void {
  const leaks = forbiddenKeysIn(body);
  if (leaks.length > 0) throw new PresentationLeakError(leaks);
}

async function call<T>(
  path: string,
  schema: z.ZodType<T>,
  init?: { method?: string; body?: unknown },
): Promise<ProgramResult<T>> {
  const requestInit: RequestInit = { method: init?.method ?? "GET" };
  if (init?.body !== undefined) {
    assertSemanticBody(init.body);
    requestInit.headers = SURFACE_HEADERS;
    requestInit.body = JSON.stringify(init.body);
  }
  let response: Response;
  try {
    response = await fetch(path, requestInit);
  } catch {
    return { ok: false, status: 0, code: "api_unavailable" };
  }
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    const outcome = OutcomeEnvelopeSchema.safeParse(body);
    if (outcome.success) {
      return {
        ok: false,
        status: response.status,
        code: outcome.data.outcome.rejectionCode ?? "rejected",
        outcome: outcome.data.outcome,
      };
    }
    const detail = ApiErrorDetailSchema.safeParse(body);
    return {
      ok: false,
      status: response.status,
      code: detail.success ? detail.data.detail.code : `http_${response.status}`,
    };
  }
  const parsed = schema.safeParse(body);
  if (!parsed.success) return { ok: false, status: response.status, code: "unexpected_response" };
  return { ok: true, data: parsed.data };
}

const enc = encodeURIComponent;

function behaviorPath(projectId: string, behaviorId: string): string {
  return `/api/projects/${enc(projectId)}/behaviors/${enc(behaviorId)}`;
}

export const programApi = {
  capabilities: () => call("/api/program", ProgramCapabilitiesSchema),
  projects: () => call("/api/projects", z.array(ProjectSchema)),
  project: (projectId: string) => call(`/api/projects/${enc(projectId)}`, ProjectDetailSchema),
  behaviors: (projectId: string) =>
    call(`/api/projects/${enc(projectId)}/behaviors`, z.array(BehaviorSummarySchema)),
  history: (projectId: string, behaviorId: string) =>
    call(`${behaviorPath(projectId, behaviorId)}/history`, HistorySchema),
  revision: (projectId: string, behaviorId: string, revision: string) =>
    call(`${behaviorPath(projectId, behaviorId)}/revisions/${enc(revision)}`, RevisionRecordSchema),
  validate: (projectId: string, behaviorId: string, submission: TransactionSubmission) =>
    call(`${behaviorPath(projectId, behaviorId)}/transactions:validate`, OutcomeEnvelopeSchema, {
      method: "POST",
      body: TransactionSubmissionSchema.parse(submission),
    }),
  apply: (projectId: string, behaviorId: string, submission: TransactionSubmission) =>
    call(`${behaviorPath(projectId, behaviorId)}/transactions`, OutcomeEnvelopeSchema, {
      method: "POST",
      body: TransactionSubmissionSchema.parse(submission),
    }),
  undo: (projectId: string, behaviorId: string, transactionId: string) =>
    call(`${behaviorPath(projectId, behaviorId)}/transactions:undo`, UndoResponseSchema, {
      method: "POST",
      body: { transactionId },
    }),
  movePointer: (
    projectId: string,
    behaviorId: string,
    kind: "current" | "desired",
    body: { revision: string; expectedRevision: string | null; expectedVersion: number },
  ) =>
    call(`${behaviorPath(projectId, behaviorId)}/pointers/${kind}`, BehaviorPointerSchema, {
      method: "POST",
      body,
    }),
  compare: (
    projectId: string,
    behaviorId: string,
    query: {
      kind: "source_vs_current" | "current_vs_desired" | "source_vs_desired";
      runId?: string;
      contentSha?: string;
      itemId?: string;
    },
  ) => {
    const params = new URLSearchParams({ kind: query.kind });
    if (query.runId && query.contentSha && query.itemId) {
      params.set("runId", query.runId);
      params.set("contentSha", query.contentSha);
      params.set("itemId", query.itemId);
    }
    return call(`${behaviorPath(projectId, behaviorId)}/comparisons?${params}`, SemanticComparisonSchema);
  },
  reconciliations: (projectId: string) =>
    call(`/api/projects/${enc(projectId)}/reconciliations`, z.array(ReconciliationViewSchema)),
  resolve: (
    projectId: string,
    reconciliationId: string,
    candidateId: string,
    body: {
      decision: "accept_candidate" | "treat_as_new" | "retire" | "dismiss";
      rationale?: string;
      comparisonItemId?: string;
      projectBehaviorId?: string;
    },
  ) =>
    call(
      `/api/projects/${enc(projectId)}/reconciliations/${enc(reconciliationId)}/candidates/${enc(candidateId)}/resolution`,
      ResolutionResponseSchema,
      { method: "POST", body },
    ),
  previewPublication: (
    projectId: string,
    body: { attachmentId: string; runId: string; contentSha: string },
  ) =>
    call(`/api/projects/${enc(projectId)}/publications:preview`, PublicationPlanSchema, {
      method: "POST",
      body,
    }),
  publish: (projectId: string, body: { attachmentId: string; runId: string; contentSha: string }) =>
    call(`/api/projects/${enc(projectId)}/publications`, PublicationRecordsSchema, {
      method: "POST",
      body,
    }),
  publications: (projectId: string) =>
    call(`/api/projects/${enc(projectId)}/publications`, z.array(PublicationRecordSchema)),
};
