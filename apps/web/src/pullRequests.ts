import type { Run } from "./api/schemas";

export interface BehaviorReviewRunSelection {
  run: Run | undefined;
  stale: boolean;
  latestObservedHead: string | undefined;
}

export interface PullRequestSummary {
  /** Stable identifier for the pull request detail route. */
  key: string;
  prUrl: string | null;
  title: string | null;
  repository: string | null;
  pullRequestId: string | null;
  author: string | null;
  sourceBranch: string | null;
  targetBranch: string | null;
  /** Every run for this pull request, most recent first. */
  runs: Run[];
  latestRun: Run;
  lastRunAt: number;
  /** Summed cost of the runs that were priced; null when none of them were. */
  cost: number | null;
  /** At least one run has no cost, so `cost` understates the real spend. */
  costIncomplete: boolean;
}

/**
 * When a run happened. A run's place in time is when it started; `updated_at`
 * only stands in for a run that never recorded a start.
 */
export function runTimestamp(run: Run): number {
  for (const value of [run.created_at, run.updated_at]) {
    if (!value) continue;
    const parsed = new Date(value).valueOf();
    if (!Number.isNaN(parsed)) return parsed;
  }
  return Number.NEGATIVE_INFINITY;
}

/**
 * Runs of the same pull request share its URL. A run admitted without one is
 * its own group rather than silently merged with every other unknown.
 */
export function pullRequestKey(run: Run): string {
  return run.pr_url || `run:${run.id}`;
}

/**
 * Compare two timestamps, newest first. Subtracting them would yield NaN for
 * two runs of unknown age, leaving the comparator inconsistent and the sort
 * order undefined.
 */
export function newestFirst(left: number, right: number) {
  if (left === right) return 0;
  return left > right ? -1 : 1;
}

function optionalString(value: string | number | null | undefined): string | null {
  return value == null ? null : String(value);
}

function summarize(key: string, grouped: Run[]): PullRequestSummary {
  const runs = [...grouped].sort((left, right) =>
    newestFirst(runTimestamp(left), runTimestamp(right)),
  );
  const latestRun = runs[0];
  // An early failure never reaches the step that reports pull request details,
  // so fall back to the most recent run that did.
  const metadata = runs.find((run) => run.metadata)?.metadata;
  const priced = runs.filter((run) => run.cost_source !== "unavailable" && run.cost != null);

  return {
    key,
    prUrl: latestRun.pr_url ?? null,
    title: metadata?.title ?? null,
    repository: metadata?.repository ?? null,
    pullRequestId: optionalString(metadata?.pull_request_id),
    author: metadata?.author ?? null,
    sourceBranch: metadata?.source_branch ?? null,
    targetBranch: metadata?.target_branch ?? null,
    runs,
    latestRun,
    lastRunAt: runTimestamp(latestRun),
    cost: priced.length
      ? priced.reduce((total, run) => total + (Number(run.cost) || 0), 0)
      : null,
    costIncomplete: priced.length !== runs.length,
  };
}

function deterministicNewestRuns(runs: Run[]): Run[] {
  return [...runs].sort((left, right) => {
    const byTime = newestFirst(runTimestamp(left), runTimestamp(right));
    if (byTime) return byTime;
    if (left.id === right.id) return 0;
    return left.id < right.id ? -1 : 1;
  });
}

function observedHead(run: Run): string | undefined {
  return run.metadata?.source_revision ?? run.behavior_comparison?.head_sha ?? undefined;
}

function hasUsableBehaviorComparison(run: Run): boolean {
  return ["complete", "partial"].includes(run.behavior_comparison?.status ?? "");
}

/**
 * Select the artifact that represents the newest observed pull-request head.
 * A prior usable artifact for that head wins over a later failed or pending run.
 * Without one, prefer a current-head state candidate over a stale old artifact.
 */
export function selectBehaviorReviewRun(runs: Run[]): BehaviorReviewRunSelection {
  const newest = deterministicNewestRuns(runs);
  const latestObservedHead = newest
    .map(observedHead)
    .find((head): head is string => Boolean(head));
  const usable = newest.filter(hasUsableBehaviorComparison);
  const currentHeadRuns = latestObservedHead
    ? newest.filter((run) => observedHead(run) === latestObservedHead)
    : [];
  const currentArtifact = currentHeadRuns.find(
    (run) =>
      hasUsableBehaviorComparison(run) &&
      run.behavior_comparison?.head_sha === latestObservedHead,
  );
  const currentState = currentHeadRuns.find(
    (run) => !run.behavior_comparison || run.behavior_comparison.status === "failed",
  );
  const selected = currentArtifact ?? currentState ?? usable[0] ?? newest[0];
  const stale = Boolean(
    selected?.behavior_comparison &&
      latestObservedHead &&
      selected.behavior_comparison.head_sha !== latestObservedHead,
  );

  return { run: selected, stale, latestObservedHead };
}

/**
 * A re-run replaces the artifact of an already-`failed` or `available` comparison, so
 * polling has to follow the run rather than the envelope state: keying on `pending` alone
 * froze the panel on the superseded artifact for the whole re-run.
 */
export function behaviorComparisonRefetchInterval(terminal: boolean): 3000 | false {
  return terminal ? false : 3_000;
}

/** Group runs into pull requests, most recently run first. */
export function groupRunsByPullRequest(runs: Run[]): PullRequestSummary[] {
  const groups = new Map<string, Run[]>();
  for (const run of runs) {
    const key = pullRequestKey(run);
    const existing = groups.get(key);
    if (existing) existing.push(run);
    else groups.set(key, [run]);
  }

  return [...groups.entries()]
    .map(([key, grouped]) => summarize(key, grouped))
    .sort((left, right) => newestFirst(left.lastRunAt, right.lastRunAt));
}

/** The label a pull request is listed and titled under. */
export function pullRequestLabel(summary: PullRequestSummary): string {
  return summary.title ?? summary.prUrl ?? `Run ${summary.latestRun.id}`;
}

export function pullRequestHref(key: string): string {
  return `#/prs/${encodeURIComponent(key)}`;
}
