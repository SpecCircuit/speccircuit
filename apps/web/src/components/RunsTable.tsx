import { Table } from "@mildford/ui";
import type { Run } from "../api/schemas";
import { displayDate, dollars } from "../format";
import { StatusBadge } from "./StatusBadge";

/**
 * The runs table, shared by the flat run list and a single pull request's
 * history. The pull request column is redundant once a page is already scoped
 * to one pull request.
 */
export function RunsTable({
  runs,
  showPullRequest = true,
}: {
  runs: Run[];
  showPullRequest?: boolean;
}) {
  return (
    <Table aria-label="Analysis runs">
        <thead>
          <tr>
            <th>Run</th>
            {showPullRequest && <th>Pull request</th>}
            <th>Status</th>
            <th>Created</th>
            <th>Input / output tokens</th>
            <th>Cost</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((run) => (
            <tr key={run.id}>
              <td>
                <a href={`#/runs/${encodeURIComponent(run.id)}`}>{run.id}</a>
              </td>
              {showPullRequest && <td className="truncate">{run.pr_url ?? "—"}</td>}
              <td><StatusBadge status={run.status} /></td>
              <td>{displayDate(run.created_at)}</td>
              <td>{run.tokens_in ?? "—"} / {run.tokens_out ?? "—"}</td>
              <td>{dollars(run.cost, run.cost_source)}</td>
            </tr>
          ))}
        </tbody>
    </Table>
  );
}
