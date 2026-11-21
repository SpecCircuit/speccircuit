import { Button, Card, MetricCard, PageHeader, SectionHeader, StatusIndicator } from "@mildford/ui";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  api,
  BEHAVIOR_STEP_NAME,
  CODE_REVIEW_STEP_NAME,
  type StepRerunOverrides,
} from "../api/client";
import type { ReviewFeedbackSubmission, RunEvent } from "../api/schemas";
import { ApiState } from "../components/ApiState";
import { EventList } from "../components/EventList";
import { Findings, ReviewGaps, WithheldFindings } from "../components/Findings";
import { Modal } from "../components/Modal";
import { Pipeline } from "../components/Pipeline";
import { RunAttentionBanner } from "../components/RunAttentionBanner";
import { StatusBadge } from "../components/StatusBadge";
import { TextualBehaviorReview } from "../components/TextualBehaviorReview";
import {
  TruncatedReviewUnits,
  reviewGaps,
  reviewProfileSummary,
  truncatedReviewUnits,
  withheldFindings,
} from "../components/TruncatedReviewUnits";
import { VerificationPanel } from "../components/VerificationPanel";
import { costSourceHint, displayDate, dollars, tokens } from "../format";
import {
  behaviorComparisonRefetchInterval,
  pullRequestHref,
} from "../pullRequests";
import {
  isTerminalRunStatus,
  mergeRunEvents,
  type RunEventsConnectionState,
  useRunEvents,
} from "../hooks/useRunEvents";

const FALLBACK_INTERVAL = 15_000;

const CONNECTION_LABELS: Record<RunEventsConnectionState, string> = {
  connecting: "Connecting to live events…",
  live: "Live events",
  reconnecting: "Reconnecting…",
  complete: "Event stream complete",
  unavailable: "Live events unavailable",
};

export function RunDetailPage({ runId }: { runId: string }) {
  const queryClient = useQueryClient();
  const [eventsOpen, setEventsOpen] = useState(false);
  const run = useQuery({
    queryKey: ["run", runId],
    queryFn: () => api.run(runId),
    refetchInterval: (query) =>
      isTerminalRunStatus(query.state.data?.status) ? false : FALLBACK_INTERVAL,
    retry: 1,
  });
  const terminal = isTerminalRunStatus(run.data?.status);
  const behaviorComparisonArtifactSha = run.data?.behavior_comparison?.content_sha;
  const behaviorComparison = useQuery({
    queryKey: ["run", runId, "behavior-comparison"],
    queryFn: () => api.behaviorComparison(runId),
    refetchInterval: () => behaviorComparisonRefetchInterval(terminal),
    retry: 1,
  });
  const feedbackQueryKey = [
    "run",
    runId,
    "behavior-comparison",
    "feedback",
    behaviorComparisonArtifactSha ?? behaviorComparison.data?.comparison?.id,
  ] as const;
  const behaviorFeedback = useQuery({
    queryKey: feedbackQueryKey,
    queryFn: () => api.behaviorFeedback(runId),
    enabled: Boolean(behaviorComparison.data?.comparison),
    retry: 1,
  });
  const submitBehaviorFeedback = useMutation({
    mutationFn: (feedback: ReviewFeedbackSubmission) =>
      api.submitBehaviorFeedback(runId, feedback),
    onSuccess: (saved) => queryClient.setQueryData(feedbackQueryKey, saved),
  });
  useEffect(() => {
    if (!terminal && !behaviorComparisonArtifactSha) return;
    void queryClient.invalidateQueries({
      queryKey: ["run", runId, "behavior-comparison"],
      exact: true,
    });
  }, [behaviorComparisonArtifactSha, queryClient, runId, terminal]);
  const events = useQuery({
    queryKey: ["run", runId, "events"],
    queryFn: async () => {
      const fetched = await api.events(runId);
      const cached = queryClient.getQueryData<RunEvent[]>(["run", runId, "events"]);
      return mergeRunEvents(cached, fetched);
    },
    refetchInterval: terminal ? false : FALLBACK_INTERVAL,
    retry: 1,
  });
  const connectionState = useRunEvents(runId, run.data?.status);
  const verification = useQuery({
    queryKey: ["run", runId, "verification"],
    queryFn: () => api.verification(runId),
    refetchInterval: terminal ? false : FALLBACK_INTERVAL,
    retry: 1,
  });
  const cancelVerification = useMutation({
    mutationFn: () => api.cancelVerification(runId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["run", runId, "verification"] });
      void queryClient.invalidateQueries({ queryKey: ["run", runId, "events"] });
    },
  });
  const refreshRun = () => {
    void queryClient.invalidateQueries({ queryKey: ["run", runId] });
    void queryClient.invalidateQueries({ queryKey: ["run", runId, "events"] });
    void queryClient.invalidateQueries({
      queryKey: ["run", runId, "behavior-comparison"],
    });
    void queryClient.invalidateQueries({ queryKey: ["run", runId, "verification"] });
  };
  const retry = useMutation({
    mutationFn: () => api.retryRun(runId),
    onSuccess: refreshRun,
  });
  const recover = useMutation({
    mutationFn: () => api.recoverRun(runId),
    onSuccess: refreshRun,
  });
  const rerunBehaviorStep = useMutation({
    mutationFn: (overrides: StepRerunOverrides) =>
      api.rerunStep(runId, BEHAVIOR_STEP_NAME, overrides),
    onSuccess: refreshRun,
  });
  const rerunReviewUnits = useMutation({
    mutationFn: (overrides: StepRerunOverrides) =>
      api.rerunStep(runId, CODE_REVIEW_STEP_NAME, overrides),
    onSuccess: refreshRun,
  });
  const prUrl = run.data?.pr_url;
  const rerun = useMutation({
    mutationFn: () => api.createRun(prUrl ?? "", true),
    onSuccess: (created) => {
      void queryClient.invalidateQueries({ queryKey: ["runs"] });
      window.location.hash = `#/runs/${encodeURIComponent(created.id)}`;
    },
  });
  const paused = run.data?.status?.toLowerCase() === "paused";
  const attention = useQuery({
    queryKey: ["attention"],
    queryFn: api.attention,
    enabled: paused,
    refetchInterval: paused ? 5_000 : false,
    retry: 1,
  });
  const openAttention = (attention.data ?? []).filter(
    (request) => request.run_id === runId && request.status === "open",
  );
  const health = useQuery({ queryKey: ["health"], queryFn: api.health, retry: 1 });
  const metadata = run.data?.metadata;
  const profile = reviewProfileSummary(run.data?.steps ?? run.data?.pipeline ?? []);
  const title = metadata?.title ?? run.data?.pr_url ?? runId;
  const canRetry = run.data?.status === "failed";
  const canRerun = Boolean(prUrl) && terminal;
  // The endpoint also rejects aborted runs, but the payload carries no abort marker;
  // that guard stays server-side and its 409 surfaces in the form.
  const canRerunBehaviorStep = terminal;
  const totalTokens =
    Number(run.data?.tokens_in ?? 0) +
    Number(run.data?.tokens_out ?? 0) +
    Number(run.data?.cache_read_tokens ?? 0) +
    Number(run.data?.cache_write_tokens ?? 0);

  return (
    <>
      <a className="back-link" href="#/runs">← All runs</a>
      <section className="detail-header">
        <PageHeader
          actions={
            <div className="header-actions">
              <StatusBadge status={run.data?.status ?? (run.isError ? "unavailable" : "loading")} />
              {canRetry && (
                <Button
                  isDisabled={retry.isPending}
                  isPending={retry.isPending}
                  onClick={() => retry.mutate()}
                  title="Re-run from the failed step, reusing already-fetched diff and cached responses"
                  type="button"
                  variant="secondary"
                >
                  {retry.isPending ? "Retrying…" : "Retry from failed step"}
                </Button>
              )}
              {run.data?.recoverable && (
                <Button
                  isDisabled={recover.isPending}
                  isPending={recover.isPending}
                  onClick={() => recover.mutate()}
                  title="Continue an interrupted run; its unfinished step may execute again"
                  type="button"
                  variant="secondary"
                >
                  {recover.isPending ? "Recovering…" : "Recover interrupted run"}
                </Button>
              )}
              {canRerun && (
                <Button
                  isDisabled={rerun.isPending}
                  isPending={rerun.isPending}
                  onClick={() => rerun.mutate()}
                  title="Analyze this pull request again from scratch, bypassing cached results; creates a new run"
                  type="button"
                  variant="secondary"
                >
                  {rerun.isPending ? "Starting…" : "Re-run analysis"}
                </Button>
              )}
            </div>
          }
          eyebrow={`Analysis run · ${runId}`}
          title={title}
        />
        {metadata && (
          <div className="detail-metadata">
            {metadata.pull_request_id && <span>Pull request {metadata.pull_request_id}</span>}
            {metadata.repository && <span>{metadata.repository}</span>}
            {metadata.author && <span>By {metadata.author}</span>}
            {(metadata.source_branch || metadata.target_branch) && (
              <span>{metadata.source_branch ?? "—"} → {metadata.target_branch ?? "—"}</span>
            )}
            {profile && (
              <span title={profile.sources.join(" ← ") || "built-in"}>
                Profile {profile.name} @ {profile.sha.slice(0, 7)}
                {profile.depth ? ` · ${profile.depth}` : ""}
              </span>
            )}
          </div>
        )}
        {run.data?.pr_url && (
          <p className="detail-links">
            <a href={run.data.pr_url}>
              {metadata?.pull_request_id ? `Open pull request ${metadata.pull_request_id}` : run.data.pr_url}
            </a>
            <a href={pullRequestHref(run.data.pr_url)}>All runs for this pull request</a>
          </p>
        )}
      </section>
      {paused && (
        <RunAttentionBanner
          onDecided={() => {
            refreshRun();
            void queryClient.invalidateQueries({ queryKey: ["runs"] });
          }}
          requests={openAttention}
        />
      )}
      {retry.isError && <ApiState error={retry.error} label="Retry failed" />}
      {recover.isError && <ApiState error={recover.error} label="Recovery failed" />}
      {rerun.isError && <ApiState error={rerun.error} label="Re-run failed" />}

      {run.isError && <ApiState error={run.error} label="Run unavailable" />}
      {run.isLoading && <p className="quiet">Loading run…</p>}
      {run.data && (
        <>
          <section className="metrics-grid" aria-label="Run metrics">
            <MetricCard label="Created" value={displayDate(run.data.created_at)} />
            <MetricCard label="Updated" value={displayDate(run.data.updated_at)} />
            <div className="metric-wrap" title="Uncached input + cache writes + cache reads + output. Cached input is billed at a reduced rate.">
              <MetricCard
                label="Tokens"
                supportingText={`${tokens(run.data.tokens_in)} in · ${tokens(run.data.tokens_out)} out · ${tokens(run.data.cache_write_tokens)} cache write · ${tokens(run.data.cache_read_tokens)} cache read`}
                value={tokens(totalTokens)}
              />
            </div>
            <div className="metric-wrap" title={costSourceHint(run.data.cost_source)}>
              <MetricCard
                label="Cost"
                supportingText={run.data.cost_source ? `source: ${run.data.cost_source}` : undefined}
                value={dollars(run.data.cost, run.data.cost_source)}
              />
            </div>
          </section>
          <Card className="content-card" padding="spacious">
            <SectionHeader title="Pipeline" />
            <Pipeline
              runStatus={run.data.status}
              steps={run.data.steps ?? run.data.pipeline ?? []}
              verification={verification.data}
            />
          </Card>
          <TextualBehaviorReview
            comparisonContentSha={behaviorComparisonArtifactSha}
            envelope={behaviorComparison.data}
            error={behaviorComparison.error}
            verification={verification.data?.overlays}
            feedback={{
              envelope: behaviorFeedback.data,
              error: behaviorFeedback.error,
              loading: behaviorFeedback.isLoading,
              onSubmit: (feedback) => submitBehaviorFeedback.mutate(feedback),
              pending: submitBehaviorFeedback.isPending,
              submissionError: submitBehaviorFeedback.error,
            }}
            loading={behaviorComparison.isLoading}
            rerun={
              canRerunBehaviorStep
                ? {
                    error: rerunBehaviorStep.error,
                    maxCandidates: health.data?.config?.max_behavior_candidates,
                    maxPromptChars: health.data?.config?.max_behavior_prompt_chars,
                    onRerun: (overrides) => rerunBehaviorStep.mutate(overrides),
                    pending: rerunBehaviorStep.isPending,
                  }
                : undefined
            }
            runId={runId}
            selectedHead={
              run.data.behavior_comparison?.head_sha ?? metadata?.source_revision ?? undefined
            }
          />
          <VerificationPanel
            cancelError={cancelVerification.error}
            cancelPending={cancelVerification.isPending}
            error={verification.error}
            loadStream={(evidenceId, stream, reportIndex) =>
              api.verificationEvidence(runId, evidenceId, stream, reportIndex)
            }
            loading={verification.isLoading}
            onCancel={() => cancelVerification.mutate()}
            view={verification.data}
          />
          <Card className="content-card" padding="spacious">
            <SectionHeader
              actions={<Button isDisabled title="Challenge is not available yet" type="button" variant="secondary">Challenge</Button>}
              title="Structured findings"
            />
            {terminal && (
              <TruncatedReviewUnits
                error={rerunReviewUnits.error}
                onRerun={(overrides) => rerunReviewUnits.mutate(overrides)}
                pending={rerunReviewUnits.isPending}
                units={truncatedReviewUnits(run.data.steps ?? run.data.pipeline ?? [])}
              />
            )}
            <ReviewGaps gaps={reviewGaps(run.data.steps ?? run.data.pipeline ?? [])} />
            <Findings findings={run.data.findings ?? []} />
            <WithheldFindings withheld={withheldFindings(run.data.steps ?? run.data.pipeline ?? [])} />
          </Card>
        </>
      )}

      <Card className="content-card" padding="spacious">
        <SectionHeader
          actions={
            <StatusIndicator
              announce
              state={connectionState === "live" ? "online" : connectionState === "unavailable" ? "offline" : connectionState === "complete" ? "neutral" : "busy"}
            >
              {CONNECTION_LABELS[connectionState]}
            </StatusIndicator>
          }
          title="Events"
        />
        {events.isError && <ApiState error={events.error} label="Events unavailable" />}
        {events.isLoading && <p className="quiet">Loading events…</p>}
        {events.data && (
          <p className="events-summary">
            <Button
              isDisabled={events.data.length === 0}
              onClick={() => setEventsOpen(true)}
              size="small"
              type="button"
              variant="ghost"
            >
              {events.data.length === 1 ? "1 event" : `${events.data.length} events`}
            </Button>
            <span className="quiet">
              {events.data.length === 0
                ? "No events have been recorded."
                : "Open the full timeline for this run."}
            </span>
          </p>
        )}
      </Card>

      <Modal onClose={() => setEventsOpen(false)} open={eventsOpen} title={`Events · ${runId}`}>
        {events.data && <EventList events={events.data} />}
      </Modal>
    </>
  );
}
