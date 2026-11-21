import { Card, PageHeader, SectionHeader } from "@mildford/ui";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { AttentionRequest } from "../api/schemas";
import { ApiState, EmptyState } from "../components/ApiState";
import { AttentionDecisionForm } from "../components/AttentionDecisionForm";
import { StatusBadge } from "../components/StatusBadge";

function displayDate(value?: string | null) {
  if (!value) return undefined;
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString();
}

function AttentionCard({ request }: { request: AttentionRequest }) {
  const requestId = request.request_id ?? request.id;
  const requestedAt = displayDate(request.requested_at ?? request.created_at);

  return (
    <article>
      <Card className="attention-card" padding="spacious">
        <p className="eyebrow">{request.type ?? "Human decision"}</p>
        <SectionHeader
          actions={<StatusBadge status={request.status} />}
          headingLevel={3}
          title={request.reason ?? request.message ?? `Request ${requestId ?? "unknown"}`}
        />
        {request.rationale && <p>{request.rationale}</p>}
      {request.run_id && <p>Run: <a href={`#/runs/${encodeURIComponent(request.run_id)}`}>{request.run_id}</a></p>}
      {requestedAt && <p className="quiet">Requested: {requestedAt}</p>}
      {request.context && <pre>{JSON.stringify(request.context, null, 2)}</pre>}
      <AttentionDecisionForm request={request} />
      </Card>
    </article>
  );
}

export function AttentionPage() {
  const attention = useQuery({
    queryKey: ["attention"],
    queryFn: api.attention,
    refetchInterval: 5_000,
    retry: 1,
  });

  return (
    <>
      <PageHeader
        className="page-header"
        description="Review paused work and make explicit, auditable decisions."
        eyebrow="Human-in-the-loop"
        title="Attention queue"
      />
      {attention.isError && <ApiState error={attention.error} />}
      {attention.isLoading && <p className="quiet">Loading attention requests…</p>}
      {attention.data?.length === 0 && <EmptyState>The attention queue is clear.</EmptyState>}
      <div className="card-list">
        {attention.data?.map((request, index) => (
          <AttentionCard request={request} key={request.request_id ?? request.id ?? index} />
        ))}
      </div>
    </>
  );
}
