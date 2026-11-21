import { Button, TextField } from "@mildford/ui";
import { useState } from "react";
import { z } from "zod";
import { CODE_REVIEW_STEP_NAME, type StepRerunOverrides } from "../api/client";
import {
  type PipelineStep,
  type ReviewProfileSummary,
  ReviewProfileSummarySchema,
  type WithheldFinding,
  WithheldFindingSchema,
} from "../api/schemas";
import { ApiState } from "./ApiState";

const ReviewUnitSchema = z
  .object({
    label: z.string(),
    challenge_truncated: z.boolean().optional(),
    tool_budget: z.number().optional(),
  })
  .passthrough();

const ReviewGapSchema = z
  .object({
    code: z.string(),
    count: z.number().optional(),
    units: z.array(z.string()).optional(),
    paths: z.array(z.string()).optional(),
  })
  .passthrough();

export type ReviewGap = z.infer<typeof ReviewGapSchema>;

const ReviewOutputSchema = z
  .object({
    gaps: z.array(ReviewGapSchema).optional(),
    review_units: z.array(ReviewUnitSchema).optional(),
    withheld_findings: z.array(WithheldFindingSchema).optional(),
  })
  .passthrough();

export type ReviewUnit = z.infer<typeof ReviewUnitSchema>;

/** Review units of the latest code review whose refutation ran out of tools or turns. */
export function truncatedReviewUnits(steps: readonly PipelineStep[]): ReviewUnit[] {
  const review = [...steps].reverse().find((step) => step.name === CODE_REVIEW_STEP_NAME);
  const parsed = ReviewOutputSchema.safeParse(review?.payload?.output);
  if (!parsed.success) return [];
  return (parsed.data.review_units ?? []).filter((unit) => unit.challenge_truncated === true);
}

/** Every way the latest code review fell short of reading the whole change. */
export function reviewGaps(steps: readonly PipelineStep[]): ReviewGap[] {
  const review = [...steps].reverse().find((step) => step.name === CODE_REVIEW_STEP_NAME);
  const parsed = ReviewOutputSchema.safeParse(review?.payload?.output);
  return parsed.success ? (parsed.data.gaps ?? []) : [];
}

/** Findings the latest code review's validation kept out of the reported list. */
export function withheldFindings(steps: readonly PipelineStep[]): WithheldFinding[] {
  const review = [...steps].reverse().find((step) => step.name === CODE_REVIEW_STEP_NAME);
  const parsed = ReviewOutputSchema.safeParse(review?.payload?.output);
  return parsed.success ? (parsed.data.withheld_findings ?? []) : [];
}

/** The review profile a run resolved, from the step that records it in its output. */
export function reviewProfileSummary(
  steps: readonly PipelineStep[],
): ReviewProfileSummary | undefined {
  for (const step of [...steps].reverse()) {
    const parsed = ReviewProfileSummarySchema.safeParse(
      (step.payload?.output as { review_profile?: unknown } | undefined)?.review_profile,
    );
    if (parsed.success) return parsed.data;
  }
  return undefined;
}

const DEFAULT_EXTRA_TOOL_CALLS = 20;
const MAX_EXTRA_TOOL_CALLS = 100;

export interface TruncatedReviewUnitsProps {
  units: readonly ReviewUnit[];
  error?: unknown;
  pending?: boolean;
  onRerun: (overrides: StepRerunOverrides) => void;
}

export function TruncatedReviewUnits({
  units,
  error,
  pending = false,
  onRerun,
}: TruncatedReviewUnitsProps) {
  const [extra, setExtra] = useState(String(DEFAULT_EXTRA_TOOL_CALLS));
  if (units.length === 0) return null;
  const parsedExtra = Number(extra);
  const extraError =
    Number.isSafeInteger(parsedExtra) && parsedExtra >= 1 && parsedExtra <= MAX_EXTRA_TOOL_CALLS
      ? undefined
      : `Enter a whole number between 1 and ${MAX_EXTRA_TOOL_CALLS}.`;
  const single = units.length === 1;

  return (
    <form
      aria-label="Refutation cut short"
      className="review-units__rerun"
      onSubmit={(event) => {
        event.preventDefault();
        if (extraError || pending) return;
        onRerun({
          boost_units: units.map((unit) => unit.label),
          boost_tool_calls: parsedExtra,
        });
      }}
    >
      <h3>Refutation cut short</h3>
      <p className="quiet">
        The refutation pass ran out of tool calls in{" "}
        {single ? "one review unit" : `${units.length} review units`}, so{" "}
        {single ? "its" : "their"} findings and clean verdicts were not fully challenged.
      </p>
      <ul className="review-units__list">
        {units.map((unit) => (
          <li key={unit.label}>
            <code>{unit.label}</code>
            {unit.tool_budget !== undefined && (
              <span className="quiet"> · {unit.tool_budget} tool calls</span>
            )}
          </li>
        ))}
      </ul>
      <TextField
        description="Added to each listed unit's tool budget; other units keep theirs."
        error={extraError}
        inputMode="numeric"
        label="Extra tool calls per unit"
        max={MAX_EXTRA_TOOL_CALLS}
        min={1}
        onChange={(event) => setExtra(event.target.value)}
        type="number"
        value={extra}
      />
      <p className="quiet">
        Re-executes the code review, verification, and summary; the new review replaces
        these findings. With the response cache on, units that keep their budget usually
        replay from it.
      </p>
      <Button isDisabled={Boolean(extraError) || pending} isPending={pending} type="submit" variant="primary">
        {pending ? "Re-running…" : single ? "Re-run this unit" : "Re-run these units"}
      </Button>
      {error != null && <ApiState error={error} label="Review re-run failed" />}
    </form>
  );
}
