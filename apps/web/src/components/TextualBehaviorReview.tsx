import { Button, Card, SectionHeader, Spinner, TextField } from "@mildford/ui";
import { useId, useState, type ReactNode } from "react";
import type { StepRerunOverrides } from "../api/client";
import type {
  BehaviorComparison,
  BehaviorComparisonCounts,
  BehaviorComparisonEnvelope,
  BehaviorModel,
  BehaviorStep,
  BehaviorTextProjection,
  ReviewFeedbackEnvelope,
  ReviewFeedbackSubmission,
  ReviewFeedbackVerdict,
  VerificationOverlayView,
} from "../api/schemas";
import { ApiState } from "./ApiState";
import { BehaviorDiagram, type DiagramMode } from "./BehaviorDiagram";
import { StatusBadge } from "./StatusBadge";
import { VerificationInspector } from "./VerificationInspector";
import { indexVerificationOverlay, overlayAppliesTo } from "./verificationOverlay";

/** Find one step anywhere in a canonical model; the diagram reports selection by ID. */
export function findBehaviorStep(model: BehaviorModel | null, stepId: string | undefined): BehaviorStep | undefined {
  if (!model || !stepId) return undefined;
  const pending: BehaviorStep[] = [...model.body];
  while (pending.length > 0) {
    const step = pending.shift() as BehaviorStep;
    if (step.id === stepId) return step;
    if (step.type === "decision") pending.push(...step.yes, ...step.no);
    else if (step.type === "loop") pending.push(...step.body);
  }
  return undefined;
}

/** The overlay for one comparison item; only the exact after-revision overlay applies. */
export function overlayForItem(
  overlays: VerificationOverlayView[] | undefined,
  itemId: string,
  after: BehaviorModel | null,
) {
  if (!overlays || !after) return null;
  const match = overlays.find(
    (entry) => entry.itemId === itemId && overlayAppliesTo(entry.overlay, after),
  );
  return match ? match.overlay : null;
}

export type ProjectionMode = DiagramMode;
type ReviewView = "diagram" | "text";

export function projectionForMode(
  projection: BehaviorTextProjection,
  mode: ProjectionMode,
): string {
  return projection[mode];
}

export function BehaviorTextFallback({
  mode,
  projection,
}: {
  mode: ProjectionMode;
  projection: BehaviorTextProjection;
}) {
  return (
    <pre className="behavior-review__projection" tabIndex={0}>
      <code>{projectionForMode(projection, mode)}</code>
    </pre>
  );
}

function shortSha(sha: string | undefined): string {
  return sha ? sha.slice(0, 8) : "unknown";
}

function AggregateCounts({ counts }: { counts: BehaviorComparisonCounts }) {
  return (
    <dl className="behavior-review__counts" aria-label="Behavior comparison counts">
      <div><dt>Modified</dt><dd>{counts.modifiedBehaviors}</dd></div>
      <div><dt>Added</dt><dd>{counts.addedBehaviors}</dd></div>
      <div><dt>Removed</dt><dd>{counts.removedBehaviors}</dd></div>
      <div><dt>Uncertain</dt><dd>{counts.uncertainBehaviors}</dd></div>
    </dl>
  );
}

function ReviewItems({ items }: { items: string[] }) {
  return <ul>{items.map((item, index) => <li key={`${index}:${item}`}>{item}</li>)}</ul>;
}

function StateReviewList({ items, title }: { items: string[]; title: string }) {
  if (items.length === 0) return null;
  return (
    <section className="behavior-review__notes">
      <h3>{title}</h3>
      <ReviewItems items={items} />
    </section>
  );
}

function ArticleReviewList({ items, title }: { items: string[]; title: string }) {
  if (items.length === 0) return null;
  return (
    <section className="behavior-review__notes">
      <h4>{title}</h4>
      <ReviewItems items={items} />
    </section>
  );
}

export interface BehaviorRerunProps {
  /** Configured ceiling, so the field starts from what actually produced the failure. */
  maxCandidates?: number;
  maxPromptChars?: number;
  error?: unknown;
  pending?: boolean;
  onRerun: (overrides: StepRerunOverrides) => void;
}

const DEFAULT_MAX_PROMPT_CHARS = 120_000;
const DEFAULT_MAX_CANDIDATES = 8;

function positiveInteger(value: string): number | undefined {
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : undefined;
}

export function BehaviorRerunForm({
  maxCandidates,
  maxPromptChars,
  error,
  pending = false,
  onRerun,
}: BehaviorRerunProps) {
  // Truncating evidence is the failure this control exists to escape, so the prompt
  // budget starts at double the ceiling that truncated it.
  const [promptChars, setPromptChars] = useState(
    String((maxPromptChars ?? DEFAULT_MAX_PROMPT_CHARS) * 2),
  );
  const [candidates, setCandidates] = useState(
    String(maxCandidates ?? DEFAULT_MAX_CANDIDATES),
  );
  const parsedPromptChars = positiveInteger(promptChars);
  const parsedCandidates = positiveInteger(candidates);
  const promptCharsError =
    parsedPromptChars === undefined || parsedPromptChars > 1_000_000
      ? "Enter a whole number between 1 and 1,000,000."
      : undefined;
  const candidatesError =
    parsedCandidates === undefined || parsedCandidates > 64
      ? "Enter a whole number between 1 and 64."
      : undefined;
  const invalid = Boolean(promptCharsError || candidatesError);

  return (
    <form
      className="behavior-review__rerun"
      onSubmit={(event) => {
        event.preventDefault();
        if (invalid || pending) return;
        onRerun({
          max_behavior_prompt_chars: parsedPromptChars,
          max_behavior_candidates: parsedCandidates,
        });
      }}
    >
      <h3>Re-run behavior comparison</h3>
      <p className="quiet">
        Re-executes only this step and the summary that quotes it; the rest of the run is
        kept. Raising the prompt budget is what lets truncated evidence through, and the
        step makes fresh model calls.
      </p>
      <div className="behavior-review__rerun-fields">
        <TextField
          description="Characters of evidence allowed into one analyzer prompt."
          error={promptCharsError}
          inputMode="numeric"
          label="Prompt budget"
          min={1}
          max={1_000_000}
          onChange={(event) => setPromptChars(event.target.value)}
          type="number"
          value={promptChars}
        />
        <TextField
          description="Behaviors the analyzer may reconstruct."
          error={candidatesError}
          inputMode="numeric"
          label="Candidates"
          min={1}
          max={64}
          onChange={(event) => setCandidates(event.target.value)}
          type="number"
          value={candidates}
        />
      </div>
      <Button isDisabled={invalid || pending} isPending={pending} type="submit" variant="primary">
        {pending ? "Re-running…" : "Re-run this step"}
      </Button>
      {error != null && <ApiState error={error} label="Step re-run failed" />}
    </form>
  );
}

const FEEDBACK_VERDICTS: ReadonlyArray<{
  value: ReviewFeedbackVerdict;
  label: string;
}> = [
  { value: "helpful_correct", label: "Helpful and correct" },
  { value: "partially_correct", label: "Partially correct" },
  { value: "incorrect", label: "Incorrect" },
  { value: "missed_behavior", label: "Missed behavior" },
  { value: "false_positive", label: "False positive" },
];

const FEEDBACK_LABELS = Object.fromEntries(
  FEEDBACK_VERDICTS.map(({ value, label }) => [value, label]),
) as Record<ReviewFeedbackVerdict, string>;

export interface BehaviorFeedbackProps {
  envelope?: ReviewFeedbackEnvelope;
  error?: unknown;
  loading?: boolean;
  pending?: boolean;
  submissionError?: unknown;
  onSubmit: (feedback: ReviewFeedbackSubmission) => void;
}

export function feedbackSubmissionFor(
  envelope: ReviewFeedbackEnvelope,
  values: {
    verdict: ReviewFeedbackVerdict;
    behaviorReviewId?: string;
    correction?: string;
    comment?: string;
  },
): ReviewFeedbackSubmission {
  const correction = values.correction?.trim();
  const comment = values.comment?.trim();
  return {
    schemaVersion: 1,
    comparisonId: envelope.comparisonId,
    comparisonContentSha: envelope.comparisonContentSha,
    baseSha: envelope.baseSha,
    headSha: envelope.headSha,
    behaviorReviewId: values.behaviorReviewId ?? null,
    verdict: values.verdict,
    ...(correction ? { correction } : {}),
    ...(comment ? { comment } : {}),
  };
}

function FeedbackPanel({
  comparison,
  comparisonContentSha,
  feedback,
  selectedBehaviorId,
  selectedBehaviorTitle,
}: {
  comparison: BehaviorComparison;
  comparisonContentSha?: string;
  feedback: BehaviorFeedbackProps;
  selectedBehaviorId?: string;
  selectedBehaviorTitle?: string;
}) {
  const [verdict, setVerdict] = useState<ReviewFeedbackVerdict>();
  const [correction, setCorrection] = useState("");
  const [comment, setComment] = useState("");
  const envelope = feedback.envelope;
  const current = Boolean(
    envelope &&
      envelope.comparisonId === comparison.id &&
      (!comparisonContentSha || envelope.comparisonContentSha === comparisonContentSha) &&
      envelope.baseSha === comparison.baseSha &&
      envelope.headSha === comparison.headSha,
  );

  return (
    <section className="behavior-review__feedback" aria-labelledby="behavior-feedback-title">
      <h3 id="behavior-feedback-title">Reviewer feedback</h3>
      <p className="quiet">
        Saved against this exact comparison and immutable base/head revisions
        {selectedBehaviorTitle ? `; currently reviewing ${selectedBehaviorTitle}` : ""}.
      </p>
      {feedback.loading && <p role="status">Loading saved feedback…</p>}
      {feedback.error != null && <ApiState error={feedback.error} label="Feedback unavailable" />}
      {envelope && !current && (
        <p className="behavior-review__state" role="alert">
          The comparison changed. Reload saved feedback before submitting.
        </p>
      )}
      {envelope && current && (
        <>
          <form
            className="behavior-review__feedback-form"
            onSubmit={(event) => {
              event.preventDefault();
              if (!verdict || feedback.pending) return;
              feedback.onSubmit(
                feedbackSubmissionFor(envelope, {
                  verdict,
                  behaviorReviewId: selectedBehaviorId,
                  correction,
                  comment,
                }),
              );
            }}
          >
            <fieldset>
              <legend>How accurate was this review?</legend>
              <div className="behavior-review__feedback-verdicts">
                {FEEDBACK_VERDICTS.map((option) => (
                  <label key={option.value}>
                    <input
                      checked={verdict === option.value}
                      name="behavior-feedback-verdict"
                      onChange={() => setVerdict(option.value)}
                      type="radio"
                      value={option.value}
                    />
                    <span>{option.label}</span>
                  </label>
                ))}
              </div>
            </fieldset>
            <label>
              Correction <span className="quiet">(optional)</span>
              <textarea
                maxLength={4_000}
                onChange={(event) => setCorrection(event.target.value)}
                placeholder="Describe the behavior the review should have reported."
                rows={3}
                value={correction}
              />
            </label>
            <label>
              Comment <span className="quiet">(optional)</span>
              <textarea
                maxLength={4_000}
                onChange={(event) => setComment(event.target.value)}
                placeholder="Add context for this assessment."
                rows={3}
                value={comment}
              />
            </label>
            <Button
              isDisabled={!verdict || feedback.pending}
              isPending={feedback.pending}
              type="submit"
              variant="primary"
            >
              {feedback.pending ? "Saving…" : "Save feedback"}
            </Button>
            {feedback.submissionError != null && (
              <ApiState error={feedback.submissionError} label="Feedback submission failed" />
            )}
          </form>
          <div className="behavior-review__saved-feedback" aria-live="polite">
            <h4>Saved feedback</h4>
            {envelope.feedback.length === 0 ? (
              <p className="quiet">No feedback saved yet.</p>
            ) : (
              <ul>
                {envelope.feedback.map((item) => {
                  const behavior = comparison.behaviors.find(
                    (candidate) => candidate.id === item.behaviorReviewId,
                  );
                  return (
                    <li key={item.id}>
                      <strong>{FEEDBACK_LABELS[item.verdict]}</strong>
                      <span className="quiet">
                        {behavior ? `For ${behavior.title}` : "For the comparison"}
                        {` · ${new Date(item.createdAt).toLocaleString()}`}
                      </span>
                      {item.correction && <p><b>Correction:</b> {item.correction}</p>}
                      {item.comment && <p><b>Comment:</b> {item.comment}</p>}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </>
      )}
    </section>
  );
}

export interface TextualBehaviorReviewProps {
  envelope: BehaviorComparisonEnvelope | undefined;
  runId: string;
  comparisonContentSha?: string;
  error?: unknown;
  feedback?: BehaviorFeedbackProps;
  latestObservedHead?: string;
  loading?: boolean;
  rerun?: BehaviorRerunProps;
  selectedHead?: string;
  stale?: boolean;
  /** Exact verification overlays per comparison item; unmapped checks stay run-level. */
  verification?: VerificationOverlayView[];
}

export function TextualBehaviorReview({
  envelope,
  runId,
  comparisonContentSha,
  error,
  feedback,
  latestObservedHead,
  loading = false,
  rerun,
  selectedHead,
  stale = false,
  verification,
}: TextualBehaviorReviewProps) {
  const [mode, setMode] = useState<ProjectionMode>("changes");
  const [view, setView] = useState<ReviewView>("diagram");
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [selectedStepId, setSelectedStepId] = useState<string | undefined>(undefined);
  const projectionId = useId();
  const comparison = envelope?.comparison;
  const itemIndex = comparison ? Math.min(selectedIndex, comparison.behaviors.length - 1) : -1;
  const item = itemIndex >= 0 ? comparison?.behaviors[itemIndex] : undefined;
  const itemOverlay = item ? overlayForItem(verification, item.id, item.after) : null;
  const overlayIndex = itemOverlay ? indexVerificationOverlay(itemOverlay) : null;
  const selectedRun = <a href={`#/runs/${encodeURIComponent(runId)}`}>run {runId}</a>;

  let body: ReactNode;
  if (stale) {
    body = (
      <div className="behavior-review__state" role="status">
        <strong>Behavior review is stale.</strong>
        <p>
          The available artifact from {selectedRun} covers head {shortSha(comparison?.headSha ?? selectedHead)};
          the newest observed head is {shortSha(latestObservedHead)}. It is not shown as the
          current review.
        </p>
      </div>
    );
  } else if (error) {
    body = (
      <div className="behavior-review__state" role="alert">
        <strong>Behavior comparison unavailable.</strong>
        <p>{error instanceof Error ? error.message : "Unable to load the comparison."}</p>
      </div>
    );
  } else if (loading || !envelope) {
    body = <p className="behavior-review__state quiet" role="status">Loading behavior comparison…</p>;
  } else if (envelope.state === "pending") {
    body = (
      <div className="behavior-review__state behavior-review__pending" role="status">
        <Spinner label="Analyzing behavior changes" size="small" />
        <div>
          <strong>Behavior comparison in progress.</strong>
          <p>
            {selectedRun} is analyzing behavior changes
            {selectedHead ? ` for head ${shortSha(selectedHead)}` : ""}. Results appear here
            when the step finishes; this can take several minutes.
          </p>
        </div>
      </div>
    );
  } else if (envelope.state === "not_analyzed") {
    body = (
      <div className="behavior-review__state" role="status">
        <strong>Behavior comparison not analyzed.</strong>
        <p>{selectedRun} predates behavior review or did not produce an artifact.</p>
      </div>
    );
  } else if (envelope.state === "failed" || comparison?.status === "failed") {
    body = (
      <div className="behavior-review__state" role="alert">
        <strong>Behavior comparison failed.</strong>
        <p>
          No behavioral projection is available for {selectedRun}
          {comparison
            ? ` (${shortSha(comparison.baseSha)} → ${shortSha(comparison.headSha)})`
            : ""}.
        </p>
        {comparison && (
          <>
            <AggregateCounts counts={comparison.summary} />
            <div className="behavior-review__note-grid">
              <StateReviewList items={comparison.coverageNotes} title="Coverage notes" />
              <StateReviewList items={comparison.nonBehavioralSummary} title="Non-behavioral changes" />
            </div>
          </>
        )}
        {rerun && <BehaviorRerunForm {...rerun} />}
      </div>
    );
  } else if (!comparison) {
    body = (
      <div className="behavior-review__state" role="alert">
        <strong>Behavior comparison unavailable.</strong>
        <p>The API did not return an artifact for {selectedRun}.</p>
      </div>
    );
  } else if (comparison.status === "complete" && comparison.behaviors.length === 0) {
    body = (
      <div className="behavior-review__state" role="status">
        <strong>No behavioral changes detected.</strong>
        <p>
          {selectedRun} compared {shortSha(comparison.baseSha)} → {shortSha(comparison.headSha)}.
        </p>
        <AggregateCounts counts={comparison.summary} />
        <div className="behavior-review__note-grid">
          <StateReviewList items={comparison.coverageNotes} title="Coverage notes" />
          <StateReviewList items={comparison.nonBehavioralSummary} title="Non-behavioral changes" />
        </div>
      </div>
    );
  } else {
    const counts = comparison.summary;
    body = (
      <>
        {comparison.status === "partial" && (
          <p className="behavior-review__state" role="status">
            <strong>Partial behavior comparison.</strong> Review coverage notes and unresolved
            questions before relying on this result.
          </p>
        )}
        <div className="behavior-review__context">
          <span>Generated by {selectedRun}</span>
          <span>{shortSha(comparison.baseSha)} → {shortSha(comparison.headSha)}</span>
          <StatusBadge status={comparison.status} />
        </div>
        <AggregateCounts counts={counts} />
        {comparison.behaviors.length > 1 && (
          <label className="behavior-review__selector">
            Behavior
            <select
              onChange={(event) => setSelectedIndex(Number(event.target.value))}
              value={itemIndex}
            >
              {comparison.behaviors.map((behavior, index) => (
                <option key={behavior.id} value={index}>{behavior.title}</option>
              ))}
            </select>
          </label>
        )}
        {item && (
          <article className="behavior-review__item">
            <header>
              <div>
                <h3>{item.title}</h3>
                <p>{item.summary}</p>
              </div>
              <div className="behavior-review__badges">
                <StatusBadge status={item.classification.replaceAll("_", " ")} />
                <StatusBadge status={`${item.confidence} confidence`} />
              </div>
            </header>
            <div className="behavior-review__controls">
              <div className="behavior-review__modes" aria-label="Projection mode">
                {(["before", "changes", "after"] as const).map((candidate) => (
                  <Button
                    aria-controls={projectionId}
                    aria-pressed={mode === candidate}
                    key={candidate}
                    onClick={() => setMode(candidate)}
                    size="small"
                    type="button"
                    variant={mode === candidate ? "secondary" : "ghost"}
                  >
                    {candidate[0].toUpperCase() + candidate.slice(1)}
                  </Button>
                ))}
              </div>
              <div className="behavior-review__modes" aria-label="Review view">
                {(["diagram", "text"] as const).map((candidate) => (
                  <Button
                    aria-controls={projectionId}
                    aria-pressed={view === candidate}
                    key={candidate}
                    onClick={() => setView(candidate)}
                    size="small"
                    type="button"
                    variant={view === candidate ? "secondary" : "ghost"}
                  >
                    {candidate[0].toUpperCase() + candidate.slice(1)}
                  </Button>
                ))}
              </div>
            </div>
            <div id={projectionId}>
              {view === "diagram" ? (
                <BehaviorDiagram
                  after={item.after}
                  before={item.before}
                  diff={item.diff}
                  mode={mode}
                  onSelectStep={setSelectedStepId}
                  selectedStepId={selectedStepId}
                  verification={itemOverlay}
                />
              ) : (
                <BehaviorTextFallback mode={mode} projection={item.textProjection} />
              )}
            </div>
            {itemOverlay && overlayIndex && (
              <VerificationInspector
                index={overlayIndex}
                overlay={itemOverlay}
                step={findBehaviorStep(item.after, selectedStepId)}
              />
            )}
            <div className="behavior-review__note-grid">
              <ArticleReviewList items={item.coverageNotes} title="Coverage notes" />
              <ArticleReviewList items={item.assumptions} title="Assumptions" />
              <ArticleReviewList items={item.unresolvedQuestions} title="Unresolved questions" />
              <ArticleReviewList items={comparison.nonBehavioralSummary} title="Non-behavioral changes" />
              <ArticleReviewList items={comparison.coverageNotes} title="Comparison coverage" />
            </div>
          </article>
        )}
      </>
    );
  }

  return (
    <Card className="content-card behavior-review" padding="spacious">
      <SectionHeader title="Behavior review" />
      {body}
      {feedback && comparison && !stale && !error && !loading && (
        <FeedbackPanel
          comparison={comparison}
          comparisonContentSha={comparisonContentSha}
          feedback={feedback}
          selectedBehaviorId={item?.id}
          selectedBehaviorTitle={item?.title}
        />
      )}
    </Card>
  );
}
