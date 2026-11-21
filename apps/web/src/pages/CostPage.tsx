import { Card, MetricCard, PageHeader, SectionHeader, Table } from "@mildford/ui";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { ApiState, EmptyState } from "../components/ApiState";

function value(input: string | number | null | undefined) {
  return input ?? "—";
}

// An unpriced provider call has an unknown cost, not a zero one.
function dollars(input: string | number | null | undefined, source?: string | null) {
  if (source === "unavailable") return "Not priced";
  if (input == null) return "—";
  const amount = Number(input);
  return Number.isFinite(amount) ? `$${amount.toFixed(4)}` : String(input);
}

export function CostPage() {
  const cost = useQuery({
    queryKey: ["cost"],
    queryFn: api.cost,
    refetchInterval: 10_000,
    retry: 1,
  });
  const unpricedRows = (cost.data?.rows ?? []).filter(
    (row) => row.cost_source === "unavailable",
  ).length;

  return (
    <>
      <PageHeader
        actions={cost.data?.totalUsd != null ? (
          <div title={unpricedRows > 0 ? `${unpricedRows} of ${cost.data.rows.length} ledger entries are unpriced, so the true total is higher than this.` : undefined}>
            <MetricCard
              label="Total"
              supportingText={unpricedRows > 0 ? `excludes ${unpricedRows} unpriced` : undefined}
              value={dollars(cost.data.totalUsd)}
            />
          </div>
        ) : undefined}
        className="page-header"
        description="Track model usage and spend by analysis run."
        eyebrow="Usage visibility"
        title="Cost"
      />
      <Card className="content-card" padding="spacious">
        <SectionHeader actions={cost.isFetching ? <span className="quiet">Refreshing…</span> : undefined} title="Cost ledger" />
        {cost.isError && <ApiState error={cost.error} />}
        {cost.isLoading && <p className="quiet">Loading costs…</p>}
        {cost.data?.rows.length === 0 && <EmptyState>No cost entries have been recorded.</EmptyState>}
        {cost.data && cost.data.rows.length > 0 && (
          <Table aria-label="Cost ledger">
              <thead>
                <tr>
                  <th>Run</th><th>Step</th><th>Skill</th><th>Input</th><th>Output</th>
                  <th title="Tokens written to the prompt cache">Cache write</th>
                  <th title="Tokens read from the prompt cache, billed at a reduced rate">Cache read</th>
                  <th>Total tokens</th><th>Cost</th>
                </tr>
              </thead>
              <tbody>
                {cost.data.rows.map((row, index) => (
                  <tr key={`${row.run_id}-${row.step}-${row.skill}-${index}`}>
                    <td>{row.run_id ? <a href={`#/runs/${encodeURIComponent(row.run_id)}`}>{row.run_id}</a> : "—"}</td>
                    <td>{value(row.step)}</td>
                    <td>{value(row.skill)}</td>
                    <td>{value(row.input_tokens)}</td>
                    <td>{value(row.output_tokens)}</td>
                    <td>{value(row.cache_write_tokens)}</td>
                    <td>{value(row.cache_read_tokens)}</td>
                    <td>{value(row.total_tokens)}</td>
                    <td>{dollars(row.cost_usd ?? row.amount_usd, row.cost_source)}</td>
                  </tr>
                ))}
              </tbody>
          </Table>
        )}
      </Card>
    </>
  );
}
