import { Card } from "@mildford/ui";
import type { Finding, WithheldFinding } from "../api/schemas";
import type { ReviewGap } from "./TruncatedReviewUnits";
import { EmptyState } from "./ApiState";
import { StatusBadge } from "./StatusBadge";

function location(finding: Finding) {
  const path = finding.file ?? finding.path;
  if (!path) return undefined;
  if (finding.lines) {
    const [start, end] = finding.lines;
    return `${path}:${start}${end === start ? "" : `-${end}`}`;
  }
  return `${path}${finding.line ? `:${finding.line}` : ""}`;
}

const SEVERITY_RANK: Record<string, number> = { critical: 0, high: 1, medium: 2, low: 3, info: 4 };

function severityRank(finding: Finding) {
  return SEVERITY_RANK[finding.severity.toLowerCase()] ?? Object.keys(SEVERITY_RANK).length;
}

/** Most severe first; findings of equal severity keep the reviewer's order. */
export function sortFindingsBySeverity(findings: Finding[]): Finding[] {
  return findings
    .map((finding, index) => ({ finding, index }))
    .sort((left, right) => severityRank(left.finding) - severityRank(right.finding) || left.index - right.index)
    .map(({ finding }) => finding);
}

const CITATION_LABEL: Record<string, string> = {
  verified: "quote found at this line",
  moved: "line corrected: the quote is here, not where the reviewer cited it",
  not_found: "quote not found in the reviewed revision",
  undelivered: "the quote is in the file, but no tool showed the reviewer that line",
  unchecked: "not checked",
};

const WITHHELD_LABEL: Record<string, string> = {
  unanchored: "not anchored on a line the pull request's diff shows",
  unsupported: "every citation was not found or never shown to the reviewer",
};

/**
 * The short version shown above "Details": the reviewer's summary, or for findings
 * written before summaries existed, the "What breaks:" line of the explanation.
 */
export function findingSummary(finding: Finding): string | undefined {
  if (finding.summary) return finding.summary;
  const explanation = finding.explanation ?? finding.body ?? undefined;
  const breaks = explanation?.split("\n").find((line) => /^\s*What breaks:/i.test(line));
  return breaks?.replace(/^\s*What breaks:\s*/i, "") || undefined;
}

function citationText(citation: NonNullable<Finding["evidence"]>[number]) {
  const moved = citation.status === "moved" && citation.cited_line != null ? ` (cited as :${citation.cited_line})` : "";
  return `${citation.path}:${citation.line}${moved}`;
}

/** A quote that was not found models nothing, whatever the reviewer marked it as. */
function isFoundPrecedent(citation: NonNullable<Finding["evidence"]>[number]) {
  return Boolean(citation.precedent) && (citation.status === "verified" || citation.status === "moved");
}

function FindingCard({ finding, note }: { finding: Finding; note?: string }) {
  const descriptions = [finding.explanation, finding.body, finding.description, finding.message]
    .filter((value): value is string => Boolean(value))
    .filter((value, position, values) => values.indexOf(value) === position);
  const findingLocation = location(finding);
  const summary = findingSummary(finding);
  const body = (
    <>
      {descriptions.length > 0
        ? descriptions.map((description) => (
            <p className="finding__body" key={description}>{description}</p>
          ))
        : <p>No description provided.</p>}
      {findingLocation && <code>{findingLocation}</code>}
      {finding.evidence && finding.evidence.length > 0 && (
        <div className="finding__evidence">
          <strong>Cited code</strong>
          <ul>
            {finding.evidence.map((citation) => (
              <li key={`${citation.path}:${citation.line}:${citation.quote}`} data-status={citation.status}>
                <code>{citationText(citation)}</code>{" "}
                <span className="quiet">
                  {CITATION_LABEL[citation.status] ?? citation.status}
                  {isFoundPrecedent(citation) && " · the suggested change is modeled on this line"}
                </span>
                <pre>{citation.quote}</pre>
              </li>
            ))}
          </ul>
        </div>
      )}
      {finding.reproduction && (
        <div className="finding__reproduction">
          <strong>Repro (not run)</strong>
          <pre>{finding.reproduction}</pre>
        </div>
      )}
      {finding.unverified && finding.unverified.length > 0 && (
        <div className="finding__unverified">
          <strong>Not verified</strong>
          <ul>
            {finding.unverified.map((claim) => <li key={claim}>{claim}</li>)}
          </ul>
        </div>
      )}
      {finding.confidence != null && (
        <p className="quiet" title="The reviewer's own estimated probability that this finding is real.">
          Confidence: {finding.confidence} — the reviewer's own estimate, not a measurement
        </p>
      )}
      {finding.suggested_question && (
        <p><strong>Suggested question:</strong> {finding.suggested_question}</p>
      )}
      {finding.suggested_change && (
        <div className="finding__suggestion">
          <strong>Suggested change</strong>
          <p>{finding.suggested_change}</p>
        </div>
      )}
    </>
  );

  return (
    <Card className="finding" padding="compact">
      <div className="finding__header">
        <strong>{finding.title ?? finding.category}</strong>
        <StatusBadge status={finding.severity} />
      </div>
      {note && <p className="quiet finding__withheld-reason">{note}</p>}
      {finding.anchor && <code className="finding__anchor">{finding.anchor}</code>}
      {summary ? (
        <>
          <p className="finding__summary">{summary}</p>
          <details className="finding__details">
            <summary>Details</summary>
            {body}
          </details>
        </>
      ) : body}
    </Card>
  );
}

const GAP_LABEL: Record<string, string> = {
  diff_truncated: "the provider returned only part of the diff",
  review_unit_failed: "a review unit failed, so its files were not reviewed",
  files_not_reviewed: "files in scope got no clean or findings verdict",
  refutation_truncated: "the refutation pass ran out of budget",
  citations_unchecked: "citations past the lookup limit were not checked",
  search_truncated: "repository searches hit their result cap",
  fetch_limit_reached: "the reviewer hit the on-demand file limit",
};

function gapText(gap: ReviewGap): string {
  const label = GAP_LABEL[gap.code] ?? gap.code.replaceAll("_", " ");
  const named = gap.units ?? gap.paths;
  if (named?.length) return `${label}: ${named.join(", ")}`;
  return gap.count != null ? `${label} (${gap.count})` : label;
}

/** Why the review cannot be read as clean: shown above its findings. */
export function ReviewGaps({ gaps }: { gaps: readonly ReviewGap[] }) {
  if (!gaps.length) return null;
  return (
    <div className="review-gaps" role="note">
      <strong>Review incomplete.</strong> The findings below are what it found, not proof the
      rest is clean.
      <ul>
        {gaps.map((gap) => <li key={gap.code}>{gapText(gap)}</li>)}
      </ul>
    </div>
  );
}

/** Findings product code kept out of the reported list, with the reason for each. */
export function WithheldFindings({ withheld }: { withheld: readonly WithheldFinding[] }) {
  if (!withheld.length) return null;
  return (
    <details className="finding-withheld">
      <summary>Withheld by validation ({withheld.length})</summary>
      <div className="finding-list">
        {withheld.map((item, index) => (
          <article key={`${item.reason}-${index}`}>
            <FindingCard
              finding={item.finding}
              note={`Withheld: ${WITHHELD_LABEL[item.reason] ?? item.reason}`}
            />
          </article>
        ))}
      </div>
    </details>
  );
}

export function Findings({ findings }: { findings: Finding[] }) {
  if (!findings.length) return <EmptyState>No structured findings have been reported.</EmptyState>;

  return (
    <div className="finding-list">
      {sortFindingsBySeverity(findings).map((finding, index) => (
        <article key={finding.id ?? `${finding.category}-${index}`}>
          <FindingCard finding={finding} />
        </article>
      ))}
    </div>
  );
}
