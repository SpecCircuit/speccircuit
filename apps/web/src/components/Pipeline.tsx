import { ProgressStepper, type ProgressStepStatus } from "@mildford/ui";
import { ARTIFACT_FAILURE_STATUSES, type PipelineStep } from "../api/schemas";

// The flow owns its phases and records them on every run, so they are read from the
// API rather than restated here. A copy in this file drifted from the flow it
// described and labelled the behavior comparison "Jira check" for as long as it did.

function progressStatus(status: string): ProgressStepStatus {
  const normalized = status.toLowerCase().replace(/[\s-]+/g, "_");
  if (["complete", "completed", "succeeded", "ok", "approved", "skipped"].includes(normalized)) return "complete";
  if (["failed", "rejected", "error", "aborted", "cancelled"].includes(normalized)) return "error";
  if (["running", "active", "current", "started", "processing", "in_progress", "paused", "waiting", "attention"].includes(normalized)) return "current";
  return "upcoming";
}

function stepNumber(step: PipelineStep): number {
  const parsed = Number(step.step);
  return Number.isFinite(parsed) ? parsed : Number.POSITIVE_INFINITY;
}

// The engine records STEP_COMPLETED whenever a step's callable returns, so a stage
// that ran to completion and reported a failed artifact was indistinguishable from a
// clean success. The artifact carries the real verdict; surface that instead.
export function artifactFailure(step: PipelineStep): string | null {
  const status = step.payload?.output?.status;
  if (typeof status !== "string") return null;
  const normalized = status.toLowerCase();
  return (ARTIFACT_FAILURE_STATUSES as readonly string[]).includes(normalized)
    ? normalized
    : null;
}

export const VERIFICATION_STEP_NAME = "Verification";

/** Human label for the verification view state shown beside the step's engine status. */
export function verificationStepLabel(
  verification: { state: string; gateEffect: string } | undefined,
): string | null {
  if (!verification) return null;
  switch (verification.state) {
    case "available":
      return verification.gateEffect === "blocking" ? "blocking gate" : "shadow result";
    case "disabled":
      return "disabled";
    case "skipped":
      return "skipped";
    case "pending":
      return "pending";
    case "unsupported":
      return "unsupported";
    case "infrastructure_error":
      return "infrastructure error";
    default:
      return "not verified";
  }
}

export function Pipeline({
  steps,
  runStatus,
  verification,
}: {
  steps: PipelineStep[];
  runStatus: string;
  verification?: { state: string; gateEffect: string };
}) {
  const runCompleted = ["complete", "completed", "succeeded"].includes(runStatus.toLowerCase());
  // A pause happens inside a step, so that step still reports "running" while nothing runs.
  const runPaused = runStatus.toLowerCase() === "paused";
  const ordered = [...steps].sort((left, right) => stepNumber(left) - stepNumber(right));
  const verificationLabel = verificationStepLabel(verification);
  const progressSteps = ordered.map((step, index) => {
    const status = step.status ?? (runCompleted ? "completed" : "pending");
    const failure = artifactFailure(step);
    const isVerification = step.name?.trim() === VERIFICATION_STEP_NAME;
    const progress: ProgressStepStatus = failure === "failed" ? "error" : progressStatus(status);
    const baseLabel = failure ?? (runPaused && progress === "current" ? "awaiting decision" : status);
    return {
      id: String(step.step ?? index + 1),
      label: step.name?.trim() || `Step ${step.step ?? index + 1}`,
      status: progress,
      statusLabel:
        isVerification && verificationLabel ? `${baseLabel} · ${verificationLabel}` : baseLabel,
    };
  });

  // A queued run has no steps until the flow records its phases on run_started.
  if (progressSteps.length === 0) {
    return (
      <p className="behavior-review__state quiet" role="status">
        Waiting for the run to report its pipeline…
      </p>
    );
  }

  return (
    <div className="pipeline-scroll">
      <ProgressStepper
        className="pipeline-scroll__stepper"
        label={`${progressSteps.length}-step analysis pipeline`}
        steps={progressSteps}
      />
    </div>
  );
}
