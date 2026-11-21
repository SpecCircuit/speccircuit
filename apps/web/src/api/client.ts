import { z } from "zod";
import {
  AttentionListSchema,
  BehaviorComparisonEnvelopeSchema,
  CostPayloadSchema,
  EventListSchema,
  HealthWithVerificationSchema,
  ReviewFeedbackEnvelopeSchema,
  ReviewProfileListSchema,
  RunListSchema,
  RunPayloadSchema,
  VerificationCancelResponseSchema,
  VerificationEvidenceStreamSchema,
  VerificationTextResponseSchema,
  VerificationViewSchema,
  type ReviewFeedbackSubmission,
} from "./schemas";

export type EvidenceStreamKind = "stdout" | "stderr" | "report";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status?: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

async function request<T>(
  path: string,
  schema: z.ZodType<T>,
  init?: RequestInit,
): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, init);
  } catch {
    throw new ApiError("API unavailable. Check that the backend is running.");
  }

  if (!response.ok) {
    throw new ApiError(`API request failed (${response.status})`, response.status);
  }

  const body: unknown = response.status === 204 ? undefined : await response.json();
  const parsed = schema.safeParse(body);
  if (!parsed.success) {
    throw new ApiError("API returned an unexpected response.");
  }
  return parsed.data;
}

function jsonPost(body: unknown): RequestInit {
  return {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
}

export type AttentionDecision = "resume" | "adjust" | "abort";

// Omitted keys keep the server's configured value; the endpoint forbids extras.
export interface StepRerunOverrides {
  max_behavior_prompt_chars?: number;
  max_behavior_candidates?: number;
  // Code review only: the units to review again and the tool calls each one gains.
  boost_units?: string[];
  boost_tool_calls?: number;
}

export const BEHAVIOR_STEP_NAME = "Behavior comparison";
export const CODE_REVIEW_STEP_NAME = "Code review";

export const api = {
  health: () => request("/api/health", HealthWithVerificationSchema),
  verification: (id: string) =>
    request(`/api/runs/${encodeURIComponent(id)}/verification`, VerificationViewSchema),
  verificationText: (id: string) =>
    request(
      `/api/runs/${encodeURIComponent(id)}/verification/text`,
      VerificationTextResponseSchema,
    ),
  verificationEvidence: (
    id: string,
    evidenceId: string,
    stream: EvidenceStreamKind,
    reportIndex = 0,
  ) =>
    request(
      `/api/runs/${encodeURIComponent(id)}/verification/evidence/${encodeURIComponent(evidenceId)}/${stream}?report_index=${encodeURIComponent(String(reportIndex))}`,
      VerificationEvidenceStreamSchema,
    ),
  cancelVerification: (id: string) =>
    request(
      `/api/runs/${encodeURIComponent(id)}/verification/cancel`,
      VerificationCancelResponseSchema,
      jsonPost({}),
    ),
  runs: () => request("/api/runs", RunListSchema),
  createRun: (prUrl: string, force: boolean, reviewProfile?: string) =>
    request(
      "/api/runs",
      RunPayloadSchema,
      jsonPost({ pr_url: prUrl, force, ...(reviewProfile ? { review_profile: reviewProfile } : {}) }),
    ),
  reviewProfiles: () => request("/api/review-profiles", ReviewProfileListSchema),
  run: (id: string) => request(`/api/runs/${encodeURIComponent(id)}`, RunPayloadSchema),
  behaviorComparison: (id: string) =>
    request(
      `/api/runs/${encodeURIComponent(id)}/behavior-comparison`,
      BehaviorComparisonEnvelopeSchema,
    ),
  behaviorFeedback: (id: string) =>
    request(
      `/api/runs/${encodeURIComponent(id)}/behavior-comparison/feedback`,
      ReviewFeedbackEnvelopeSchema,
    ),
  submitBehaviorFeedback: (id: string, body: ReviewFeedbackSubmission) =>
    request(
      `/api/runs/${encodeURIComponent(id)}/behavior-comparison/feedback`,
      ReviewFeedbackEnvelopeSchema,
      jsonPost(body),
    ),
  retryRun: (id: string) =>
    request(`/api/runs/${encodeURIComponent(id)}/retry`, RunPayloadSchema, jsonPost({})),
  rerunStep: (id: string, step: string, overrides: StepRerunOverrides = {}) =>
    request(
      `/api/runs/${encodeURIComponent(id)}/steps/${encodeURIComponent(step)}/rerun`,
      RunPayloadSchema,
      jsonPost(overrides),
    ),
  recoverRun: (id: string) =>
    request(`/api/runs/${encodeURIComponent(id)}/recover`, RunPayloadSchema, jsonPost({})),
  events: (id: string) =>
    request(`/api/runs/${encodeURIComponent(id)}/events`, EventListSchema),
  attention: () => request("/api/attention", AttentionListSchema),
  decideAttention: (requestId: string, decision: AttentionDecision, adjustment?: string) =>
    request(
      `/api/attention/${encodeURIComponent(requestId)}/decision`,
      z.unknown(),
      jsonPost({ decision, ...(adjustment ? { adjustment } : {}) }),
    ),
  cost: () => request("/api/cost", CostPayloadSchema),
};
