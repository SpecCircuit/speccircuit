import { Card, PageHeader, SectionHeader } from "@mildford/ui";
import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { ApiState, EmptyState } from "../components/ApiState";
import { RunsTable } from "../components/RunsTable";
import { SubmitRunForm } from "../components/SubmitRunForm";
import { ViewToggle } from "../components/ViewToggle";
import { newestFirst, runTimestamp } from "../pullRequests";

export function RunsPage() {
  const runs = useQuery({
    queryKey: ["runs"],
    queryFn: api.runs,
    refetchInterval: 5_000,
    retry: 1,
  });
  // The API already orders by start time; sorting here keeps the promised
  // order independent of that.
  const ordered = useMemo(
    () =>
      [...(runs.data ?? [])].sort((left, right) =>
        newestFirst(runTimestamp(left), runTimestamp(right)),
      ),
    [runs.data],
  );

  return (
    <>
      <PageHeader
        className="page-header"
        description="Every analysis run, newest first, across all pull requests."
        eyebrow="Pull request analysis"
        title="Runs"
      />

      <SubmitRunForm />

      <Card className="content-card" padding="spacious">
        <SectionHeader
          actions={<div className="section-actions">{runs.isFetching && <span className="quiet">Refreshing…</span>}<ViewToggle active="runs" /></div>}
          title="Recent runs"
        />
        {runs.isError && <ApiState error={runs.error} />}
        {runs.isLoading && <p className="quiet">Loading runs…</p>}
        {runs.data?.length === 0 && <EmptyState>No analysis runs yet.</EmptyState>}
        {ordered.length > 0 && <RunsTable runs={ordered} />}
      </Card>
    </>
  );
}
