import { Button, Card, MetricCard, PageHeader, SectionHeader } from "@mildford/ui";
import { useEffect, useMemo } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { ApiState, EmptyState } from "../components/ApiState";
import { RunsTable } from "../components/RunsTable";
import { StatusBadge } from "../components/StatusBadge";
import { TextualBehaviorReview } from "../components/TextualBehaviorReview";
import { VerificationPanel } from "../components/VerificationPanel";
import { displayDate, dollars, tokens } from "../format";
import { isTerminalRunStatus } from "../hooks/useRunEvents";
import {
  behaviorComparisonRefetchInterval,
  groupRunsByPullRequest,
  pullRequestLabel,
  selectBehaviorReviewRun,
} from "../pullRequests";

export function PullRequestDetailPage({ prKey }: { prKey: string }) {
  const queryClient = useQueryClient();
  const runs = useQuery({
    queryKey: ["runs"],
    queryFn: api.runs,
    refetchInterval: 5_000,
    retry: 1,
  });
  const pullRequest = useMemo(
    () => groupRunsByPullRequest(runs.data ?? []).find((summary) => summary.key === prKey),
    [runs.data, prKey],
  );

  const behaviorReview = useMemo(
    () => selectBehaviorReviewRun(pullRequest?.runs ?? []),
    [pullRequest],
  );
  const selectedReviewRunId = behaviorReview.run?.id;
  const selectedReviewRunStatus = behaviorReview.run?.status;
  const selectedReviewRunTerminal = isTerminalRunStatus(selectedReviewRunStatus);
  const selectedReviewArtifactSha = behaviorReview.run?.behavior_comparison?.content_sha;
  const comparison = useQuery({
    queryKey: ["run", selectedReviewRunId, "behavior-comparison"],
    queryFn: () => api.behaviorComparison(selectedReviewRunId ?? ""),
    enabled: Boolean(selectedReviewRunId),
    refetchInterval: () =>
      behaviorComparisonRefetchInterval(selectedReviewRunTerminal),
    retry: 1,
  });
  const verification = useQuery({
    queryKey: ["run", selectedReviewRunId, "verification"],
    queryFn: () => api.verification(selectedReviewRunId ?? ""),
    enabled: Boolean(selectedReviewRunId),
    refetchInterval: selectedReviewRunTerminal ? false : 15_000,
    retry: 1,
  });
  useEffect(() => {
    if (!selectedReviewRunId || (!selectedReviewRunTerminal && !selectedReviewArtifactSha)) return;
    void queryClient.invalidateQueries({
      queryKey: ["run", selectedReviewRunId, "behavior-comparison"],
      exact: true,
    });
  }, [
    queryClient,
    selectedReviewArtifactSha,
    selectedReviewRunId,
    selectedReviewRunTerminal,
  ]);

  const prUrl = pullRequest?.prUrl;
  const reanalyze = useMutation({
    mutationFn: () => api.createRun(prUrl ?? "", true),
    onSuccess: (created) => {
      void queryClient.invalidateQueries({ queryKey: ["runs"] });
      window.location.hash = `#/runs/${encodeURIComponent(created.id)}`;
    },
  });

  const totalTokens = (pullRequest?.runs ?? []).reduce(
    (total, run) =>
      total +
      Number(run.tokens_in ?? 0) +
      Number(run.tokens_out ?? 0) +
      Number(run.cache_read_tokens ?? 0) +
      Number(run.cache_write_tokens ?? 0),
    0,
  );

  return (
    <>
      <a className="back-link" href="#/prs">← All pull requests</a>

      {runs.isError && <ApiState error={runs.error} label="Pull requests unavailable" />}
      {runs.isLoading && <p className="quiet">Loading pull request…</p>}
      {runs.data && !pullRequest && (
        <EmptyState>This pull request has no analysis runs.</EmptyState>
      )}

      {pullRequest && (
        <>
          <section className="detail-header">
            <PageHeader
              actions={
                <div className="header-actions">
                  <StatusBadge status={pullRequest.latestRun.status} />
                  {prUrl && (
                    <Button
                      isDisabled={reanalyze.isPending}
                      isPending={reanalyze.isPending}
                      onClick={() => reanalyze.mutate()}
                      title="Analyze this pull request again from scratch, bypassing cached results; creates a new run"
                      type="button"
                      variant="secondary"
                    >
                      {reanalyze.isPending ? "Starting…" : "Re-run analysis"}
                    </Button>
                  )}
                </div>
              }
              eyebrow="Pull request"
              title={pullRequestLabel(pullRequest)}
            />
            <div className="detail-metadata">
              {pullRequest.pullRequestId && <span>Pull request {pullRequest.pullRequestId}</span>}
              {pullRequest.repository && <span>{pullRequest.repository}</span>}
              {pullRequest.author && <span>By {pullRequest.author}</span>}
              {(pullRequest.sourceBranch || pullRequest.targetBranch) && (
                <span>{pullRequest.sourceBranch ?? "—"} → {pullRequest.targetBranch ?? "—"}</span>
              )}
            </div>
            {prUrl && (
              <a href={prUrl}>
                {pullRequest.pullRequestId ? `Open pull request ${pullRequest.pullRequestId}` : prUrl}
              </a>
            )}
          </section>
          {reanalyze.isError && <ApiState error={reanalyze.error} label="Re-run failed" />}

          <section className="metrics-grid" aria-label="Pull request metrics">
            <MetricCard label="Runs" value={pullRequest.runs.length} />
            <MetricCard label="Last run" value={displayDate(pullRequest.latestRun.created_at)} />
            <MetricCard label="Tokens" value={tokens(totalTokens)} />
            <div className="metric-wrap" title={pullRequest.costIncomplete ? "At least one run of this pull request was not priced, so the total is a lower bound." : undefined}>
              <MetricCard
                label="Cost"
                value={<>{dollars(pullRequest.cost, pullRequest.cost == null ? "unavailable" : null)}{pullRequest.cost != null && pullRequest.costIncomplete && "+"}</>}
              />
            </div>
          </section>

          {behaviorReview.run && (
            <TextualBehaviorReview
              envelope={comparison.data}
              error={comparison.error}
              latestObservedHead={behaviorReview.latestObservedHead}
              loading={comparison.isLoading}
              runId={behaviorReview.run.id}
              selectedHead={
                behaviorReview.run.behavior_comparison?.head_sha ??
                behaviorReview.run.metadata?.source_revision ??
                undefined
              }
              stale={behaviorReview.stale}
              verification={behaviorReview.stale ? undefined : verification.data?.overlays}
            />
          )}
          {behaviorReview.run && (
            <VerificationPanel
              error={verification.error}
              loadStream={(evidenceId, stream, reportIndex) =>
                api.verificationEvidence(behaviorReview.run?.id ?? "", evidenceId, stream, reportIndex)
              }
              loading={verification.isLoading}
              view={verification.data}
            />
          )}

          <Card className="content-card" padding="spacious">
            <SectionHeader actions={runs.isFetching ? <span className="quiet">Refreshing…</span> : undefined} title="Runs" />
            <RunsTable runs={pullRequest.runs} showPullRequest={false} />
          </Card>
        </>
      )}
    </>
  );
}
