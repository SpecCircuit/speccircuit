import { Card, PageHeader, SectionHeader, Table } from "@mildford/ui";
import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { ApiState, EmptyState } from "../components/ApiState";
import { StatusBadge } from "../components/StatusBadge";
import { SubmitRunForm } from "../components/SubmitRunForm";
import { ViewToggle } from "../components/ViewToggle";
import { displayDate, dollars } from "../format";
import { groupRunsByPullRequest, pullRequestHref, pullRequestLabel } from "../pullRequests";

export function PullRequestsPage() {
  const runs = useQuery({
    queryKey: ["runs"],
    queryFn: api.runs,
    refetchInterval: 5_000,
    retry: 1,
  });
  const pullRequests = useMemo(() => groupRunsByPullRequest(runs.data ?? []), [runs.data]);

  return (
    <>
      <PageHeader
        className="page-header"
        description="Submit a pull request, follow the pipeline, and inspect every decision."
        eyebrow="Pull request analysis"
        title="Pull requests"
      />

      <SubmitRunForm />

      <Card className="content-card" padding="spacious">
        <SectionHeader
          actions={<div className="section-actions">{runs.isFetching && <span className="quiet">Refreshing…</span>}<ViewToggle active="prs" /></div>}
          title="Analyzed pull requests"
        />
        {runs.isError && <ApiState error={runs.error} />}
        {runs.isLoading && <p className="quiet">Loading pull requests…</p>}
        {runs.data && pullRequests.length === 0 && (
          <EmptyState>No pull requests have been analyzed yet.</EmptyState>
        )}
        {pullRequests.length > 0 && (
          <Table aria-label="Analyzed pull requests">
              <thead>
                <tr>
                  <th>Pull request</th>
                  <th>Latest status</th>
                  <th>Runs</th>
                  <th>Last run</th>
                  <th>Cost</th>
                </tr>
              </thead>
              <tbody>
                {pullRequests.map((pullRequest) => (
                  <tr key={pullRequest.key}>
                    <td>
                      <a className="pr-cell__title" href={pullRequestHref(pullRequest.key)}>
                        {pullRequestLabel(pullRequest)}
                      </a>
                      <small className="pr-cell__meta">
                        {[
                          pullRequest.repository,
                          pullRequest.pullRequestId && `PR ${pullRequest.pullRequestId}`,
                          pullRequest.author && `by ${pullRequest.author}`,
                        ]
                          .filter(Boolean)
                          .join(" · ") || pullRequest.prUrl || "No pull request details"}
                      </small>
                    </td>
                    <td><StatusBadge status={pullRequest.latestRun.status} /></td>
                    <td>{pullRequest.runs.length}</td>
                    <td>{displayDate(pullRequest.latestRun.created_at)}</td>
                    <td
                      title={
                        pullRequest.costIncomplete
                          ? "At least one run of this pull request was not priced, so the total is a lower bound."
                          : undefined
                      }
                    >
                      {dollars(pullRequest.cost, pullRequest.cost == null ? "unavailable" : null)}
                      {pullRequest.cost != null && pullRequest.costIncomplete && "+"}
                    </td>
                  </tr>
                ))}
              </tbody>
          </Table>
        )}
      </Card>
    </>
  );
}
