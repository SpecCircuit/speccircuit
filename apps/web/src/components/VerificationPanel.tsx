import { Button, Card, SectionHeader } from "@mildford/ui";
import { useState } from "react";
import type { EvidenceStreamKind } from "../api/client";
import type {
  AttemptStatus,
  CheckGateDecisionView,
  CheckStatus,
  ClaimSupportAssessmentView,
  ClaimSupportStatus,
  GateEffect,
  GateStatus,
  ReportSummaryView,
  VerificationAttemptView,
  VerificationEvidenceStream,
  VerificationEvidenceView,
  VerificationMode,
  VerificationRequestView,
  VerificationTarget,
  VerificationView,
  VerificationViewState,
} from "../api/schemas";
import { CHECK_STATE_LABELS, CLAIM_STATE_LABELS } from "./verificationOverlay";

/**
 * Run-level verification surface. The four layers stay in separate sections and keep
 * their own vocabularies: executable evidence (check status), claim-support assessment,
 * scoped protected gate decision, and the human review decision. Nothing here derives a
 * more favorable state, implies coverage, or treats a machine gate as acceptance. Raw
 * output is fetched on demand through the bounded stream endpoint and rendered escaped.
 */

export const VIEW_STATE_LABELS: Record<VerificationViewState, string> = {
  disabled: "Verification disabled",
  skipped: "Verification skipped (no kernel bound)",
  pending: "Verification pending",
  unsupported: "Verification unsupported for this provider",
  infrastructure_error: "Verification infrastructure error",
  available: "Verification records available",
  not_verified: "Not verified",
};

export const MODE_LABELS: Record<VerificationMode, string> = {
  disabled: "Mode: disabled",
  shadow: "Mode: shadow",
  blocking: "Mode: blocking",
};

export const GATE_EFFECT_LABELS: Record<GateEffect, string> = {
  none: "No gate effect",
  shadow: "Shadow result — no gate effect",
  blocking: "Blocking rollout — named protected requirements may fail Complete",
};

/** Gate labels for the panel; the satisfied state names its scope and its limits. */
export const GATE_LABELS: Record<GateStatus, string> = {
  requirements_satisfied: "Protected requirements satisfied (machine gate; not acceptance)",
  blocked: "Protected gate blocked",
  inconclusive: "Protected gate inconclusive",
  policy_denied: "Protected gate policy denied",
};

export const ATTEMPT_LABELS: Record<AttemptStatus, string> = {
  queued: "Attempt queued",
  running: "Attempt running",
  completed: "Attempt completed",
  cancelled: "Attempt cancelled",
  infrastructure_error: "Attempt infrastructure error",
  interrupted: "Attempt interrupted (cannot select a gate)",
};

const REPORT_STATE_LABELS = {
  present: "report present",
  missing: "report missing",
  oversized: "report oversized",
  truncated: "report truncated",
  unreadable: "report unreadable",
} as const;

function shortDigest(digest: string | null | undefined): string {
  if (!digest) return "—";
  const bare = digest.startsWith("sha256:") ? digest.slice(7) : digest;
  return `${bare.slice(0, 12)}…`;
}

function describeTarget(target: VerificationTarget | null): string {
  if (!target) return "general (run level; no behavior target)";
  if (target.kind === "general") {
    return target.behaviorId ? `general within behavior ${target.behaviorId}` : "general";
  }
  const step = target.stepId ? ` ${target.stepId}` : "";
  const branch = target.branch ? ` (${target.branch} branch)` : "";
  return `${target.kind}${step}${branch} @ ${shortDigest(target.behaviorRevision)}`;
}

function Codes({ codes }: { codes: readonly string[] }) {
  if (codes.length === 0) return <span className="quiet">no rationale codes</span>;
  return (
    <ul className="verification-panel__codes">
      {codes.map((code) => (
        <li key={code}><code>{code}</code></li>
      ))}
    </ul>
  );
}

function CheckStatusLabel({ status }: { status: CheckStatus }) {
  return (
    <span
      className={`verification-panel__status verification-panel__status--check-${status}`}
      data-check-status={status}
    >
      {CHECK_STATE_LABELS[status]}
    </span>
  );
}

function ClaimStatusLabel({ status }: { status: ClaimSupportStatus }) {
  return (
    <span
      className={`verification-panel__status verification-panel__status--claim-${status}`}
      data-claim-status={status}
    >
      {CLAIM_STATE_LABELS[status]}
    </span>
  );
}

function GateStatusLabel({ status }: { status: GateStatus }) {
  return (
    <span
      className={`verification-panel__status verification-panel__status--gate-${status}`}
      data-gate-status={status}
    >
      {GATE_LABELS[status]}
    </span>
  );
}

function AttemptStatusLabel({ status }: { status: AttemptStatus }) {
  return (
    <span
      className={`verification-panel__status verification-panel__status--attempt-${status}`}
      data-attempt-status={status}
    >
      {ATTEMPT_LABELS[status]}
    </span>
  );
}

function Flags({ evidence }: { evidence: VerificationEvidenceView }) {
  const flags: string[] = [];
  if (evidence.missing) flags.push("missing");
  if (evidence.truncated) flags.push("truncated");
  if (evidence.stdoutTruncated) flags.push("stdout truncated");
  if (evidence.stderrTruncated) flags.push("stderr truncated");
  if (flags.length === 0) return <span className="quiet">complete</span>;
  return (
    <span className="verification-panel__flags">
      {flags.map((flag) => (
        <span className="verification-panel__flag" data-evidence-flag={flag.replace(" ", "_")} key={flag}>
          {flag}
        </span>
      ))}
    </span>
  );
}

function ReportRow({ report }: { report: ReportSummaryView }) {
  return (
    <li data-report-state={report.state} data-parse-status={report.parseStatus}>
      <code>{report.kind}</code> {REPORT_STATE_LABELS[report.state]} · {report.parseStatus}
      {report.parseErrorCode ? <> (<code>{report.parseErrorCode}</code>)</> : null}
      {report.parseStatus === "parsed" && (
        <>
          {" · "}
          {report.tests} tests, {report.failures} failures, {report.errors} errors, {report.skipped} skipped
        </>
      )}
      {report.failureNames.length > 0 && (
        <ul className="verification-panel__codes">
          {report.failureNames.map((name) => (
            <li key={name}><code>{name}</code></li>
          ))}
          {report.failureNamesTruncated && <li className="quiet">failure names truncated</li>}
        </ul>
      )}
      {report.artifact ? <> · digest <code>{shortDigest(report.artifact.digest)}</code> ({report.artifact.sizeBytes} B)</> : null}
    </li>
  );
}

export type StreamLoader = (
  evidenceId: string,
  stream: EvidenceStreamKind,
  reportIndex?: number,
) => Promise<VerificationEvidenceStream>;

/** Collapsed by default; bytes are fetched only when the reader opens the stream. */
function StreamViewer({
  evidence,
  stream,
  loadStream,
  reportIndex = 0,
}: {
  evidence: VerificationEvidenceView;
  stream: EvidenceStreamKind;
  loadStream?: StreamLoader;
  reportIndex?: number;
}) {
  const [open, setOpen] = useState(false);
  const [loaded, setLoaded] = useState<VerificationEvidenceStream | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const artifact =
    stream === "stdout" ? evidence.stdout : stream === "stderr" ? evidence.stderr : evidence.reports[reportIndex]?.artifact ?? null;
  const label = stream === "report" ? `report ${reportIndex + 1}` : stream;
  if (!artifact) {
    return <span className="quiet" data-stream={stream} data-stream-state="absent">{label}: not retained</span>;
  }
  const toggle = () => {
    const next = !open;
    setOpen(next);
    if (next && loaded === null && loadStream) {
      loadStream(evidence.evidenceId, stream, reportIndex)
        .then((result) => setLoaded(result))
        .catch((error: unknown) => setFailed(error instanceof Error ? error.message : "Unable to load output."));
    }
  };
  return (
    <div className="verification-panel__stream" data-stream={stream} data-stream-open={open ? "true" : "false"}>
      <Button
        aria-expanded={open}
        isDisabled={!loadStream}
        onClick={toggle}
        size="small"
        type="button"
        variant="ghost"
      >
        {open ? `Hide ${label}` : `Show ${label}`} ({artifact.sizeBytes} B · {shortDigest(artifact.digest)})
      </Button>
      {open && failed && <p className="quiet" role="alert">{failed}</p>}
      {open && !failed && loaded === null && <p className="quiet" role="status">Loading bounded output…</p>}
      {open && loaded && (
        <>
          {loaded.state !== "available" && (
            <p className="quiet" data-stream-state={loaded.state}>Output {loaded.state.replace("_", " ")}.</p>
          )}
          {loaded.truncated && <p className="quiet" data-stream-truncated="true">Shown output is truncated to the view bound.</p>}
          <pre className="verification-panel__raw" data-stream-state={loaded.state}>{loaded.content}</pre>
        </>
      )}
    </div>
  );
}

function EvidenceTable({
  evidence,
  loadStream,
}: {
  evidence: VerificationEvidenceView[];
  loadStream?: StreamLoader;
}) {
  if (evidence.length === 0) return <p className="quiet">No executable evidence recorded.</p>;
  return (
    <div className="table-scroll">
      <table className="verification-panel__table">
        <thead>
          <tr>
            <th scope="col">Check</th>
            <th scope="col">Status</th>
            <th scope="col">Process</th>
            <th scope="col">Reports</th>
            <th scope="col">Output</th>
            <th scope="col">Target</th>
            <th scope="col">Rationale</th>
          </tr>
        </thead>
        <tbody>
          {evidence.map((item) => (
            <tr data-evidence-id={item.evidenceId} data-check-status={item.status} key={item.evidenceId}>
              <td>
                <code>{item.templateId}</code> v{item.templateVersion}
                <div className="quiet">{item.checkKind} · {item.evidenceKind} · attempt #{item.attemptNumber}</div>
                <div className="quiet">evidence <code>{shortDigest(item.digest)}</code> · check <code>{item.checkId}</code></div>
                {item.requirementIds.length > 0 && <div className="quiet">requirements: {item.requirementIds.join(", ")}</div>}
                {item.claimIds.length > 0 && <div className="quiet">claims: {item.claimIds.join(", ")}</div>}
              </td>
              <td>
                <CheckStatusLabel status={item.status} />
                <div><Flags evidence={item} /></div>
              </td>
              <td>
                {item.process ? (
                  <>
                    {item.process.status}
                    {item.process.exitCode !== null && <> · exit {item.process.exitCode}</>}
                    {item.process.signal !== null && <> · signal {item.process.signal}</>}
                    {item.process.limitExceeded && <> · limit {item.process.limitExceeded}</>}
                    <div className="quiet">{item.process.durationMs} ms</div>
                  </>
                ) : (
                  <span className="quiet">not executed</span>
                )}
              </td>
              <td>
                {item.reports.length === 0 ? (
                  <span className="quiet">none expected</span>
                ) : (
                  <ul className="verification-panel__reports">
                    {item.reports.map((report) => <ReportRow key={report.path} report={report} />)}
                  </ul>
                )}
              </td>
              <td>
                <StreamViewer evidence={item} loadStream={loadStream} stream="stdout" />
                <StreamViewer evidence={item} loadStream={loadStream} stream="stderr" />
                {item.reports.map((report, index) =>
                  report.artifact ? (
                    <StreamViewer evidence={item} key={report.path} loadStream={loadStream} reportIndex={index} stream="report" />
                  ) : null,
                )}
              </td>
              <td>{describeTarget(item.target)}</td>
              <td><Codes codes={item.rationaleCodes} /></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function AssessmentList({ assessments }: { assessments: ClaimSupportAssessmentView[] }) {
  if (assessments.length === 0) return <p className="quiet">No claim-support assessment recorded.</p>;
  return (
    <ul className="verification-panel__records">
      {assessments.map((assessment) => (
        <li data-assessment-id={assessment.assessmentId} data-claim-status={assessment.status} key={assessment.assessmentId}>
          <ClaimStatusLabel status={assessment.status} />
          {" · "}
          {assessment.claimKind} claim <code>{assessment.claimId}</code>
          {assessment.severity ? <> · severity {assessment.severity}</> : null}
          <dl className="verification-panel__detail">
            <div>
              <dt>Provenance</dt>
              <dd>
                {assessment.citation.origin} <code>{assessment.citation.originId}</code>
                {assessment.citation.file ? (
                  <> · <code>{assessment.citation.file}{assessment.citation.startLine === null ? "" : `:${assessment.citation.startLine}${assessment.citation.endLine !== null && assessment.citation.endLine !== assessment.citation.startLine ? `-${assessment.citation.endLine}` : ""}`}</code></>
                ) : null}
                {assessment.citation.reviewResultSha ? <> · review <code>{shortDigest(assessment.citation.reviewResultSha)}</code></> : null}
                {assessment.citation.comparisonId ? <> · comparison <code>{assessment.citation.comparisonId}</code></> : null}
              </dd>
            </div>
            <div><dt>Target</dt><dd>{describeTarget(assessment.target)}</dd></div>
            <div>
              <dt>Evidence contributions</dt>
              <dd>
                {assessment.evidence.length === 0 ? (
                  <span className="quiet">none — no linked executable evidence</span>
                ) : (
                  <ul className="verification-panel__codes">
                    {assessment.evidence.map((item) => (
                      <li data-contribution={item.contribution} key={item.evidenceId}>
                        {item.contribution} · <code>{item.checkId}</code> ({item.checkKind}, {CHECK_STATE_LABELS[item.checkStatus]})
                      </li>
                    ))}
                  </ul>
                )}
              </dd>
            </div>
            <div><dt>Rationale</dt><dd><Codes codes={assessment.rationaleCodes} /></dd></div>
            <div>
              <dt>Identity</dt>
              <dd>
                assessment <code>{shortDigest(assessment.digest)}</code> · policy <code>{shortDigest(assessment.policyDigest)}</code>
                {assessment.attemptId ? <> · attempt <code>{assessment.attemptId}</code></> : null}
                {" · "}<code>{assessment.authority}</code>
              </dd>
            </div>
          </dl>
        </li>
      ))}
    </ul>
  );
}

function DecisionList({
  decisions,
  selected,
}: {
  decisions: CheckGateDecisionView[];
  selected: Record<string, string>;
}) {
  if (decisions.length === 0) return <p className="quiet">No scoped gate decision recorded.</p>;
  const selectedIds = new Set(Object.values(selected));
  return (
    <ul className="verification-panel__records">
      {decisions.map((decision) => {
        const scopeKey = decision.scope.kind === "publication" ? "publication" : `protected_requirement:${decision.scope.requirementId}`;
        const active = selectedIds.has(decision.decisionId);
        return (
          <li
            data-decision-id={decision.decisionId}
            data-gate-scope={scopeKey}
            data-gate-selected={active ? "true" : "false"}
            data-gate-status={decision.status}
            key={decision.decisionId}
          >
            <GateStatusLabel status={decision.status} />
            {" · scope "}
            <code>{scopeKey}</code>
            {active ? <strong className="verification-panel__selected"> · selected (operationally active)</strong> : <span className="quiet"> · historical</span>}
            <dl className="verification-panel__detail">
              <div><dt>Rationale</dt><dd><Codes codes={decision.rationaleCodes} /></dd></div>
              <div><dt>Evidence</dt><dd>{decision.evidenceIds.length === 0 ? <span className="quiet">none</span> : decision.evidenceIds.map((id) => <code key={id}>{id} </code>)}</dd></div>
              <div><dt>Assessments</dt><dd>{decision.assessmentIds.length === 0 ? <span className="quiet">none</span> : decision.assessmentIds.map((id) => <code key={id}>{id} </code>)}</dd></div>
              <div><dt>Depends on</dt><dd>{decision.dependentDecisionIds.length === 0 ? <span className="quiet">none</span> : decision.dependentDecisionIds.map((id) => <code key={id}>{id} </code>)}</dd></div>
              <div>
                <dt>Identity</dt>
                <dd>
                  decision <code>{shortDigest(decision.digest)}</code> · policy <code>{decision.policyId}</code> v{decision.policyVersion} <code>{shortDigest(decision.policyDigest)}</code> · profile <code>{shortDigest(decision.profileDigest)}</code>
                  {decision.attemptId ? <> · attempt <code>{decision.attemptId}</code></> : null}
                  {" · "}<code>{decision.authority}</code>
                </dd>
              </div>
            </dl>
          </li>
        );
      })}
    </ul>
  );
}

function AttemptTable({ attempts }: { attempts: VerificationAttemptView[] }) {
  if (attempts.length === 0) return <p className="quiet">No attempt recorded.</p>;
  return (
    <div className="table-scroll">
      <table className="verification-panel__table">
        <thead>
          <tr>
            <th scope="col">#</th>
            <th scope="col">Status</th>
            <th scope="col">Cancellation</th>
            <th scope="col">Failure code</th>
            <th scope="col">Created</th>
            <th scope="col">Updated</th>
            <th scope="col">Environment</th>
            <th scope="col">Plan / run spec</th>
          </tr>
        </thead>
        <tbody>
          {attempts.map((attempt) => (
            <tr data-attempt-id={attempt.attemptId} data-attempt-status={attempt.status} key={attempt.attemptId}>
              <td>{attempt.attemptNumber}<div className="quiet"><code>{attempt.attemptId}</code></div></td>
              <td><AttemptStatusLabel status={attempt.status} /></td>
              <td>{attempt.cancellationRequested ? <span data-cancellation-requested="true">requested</span> : <span className="quiet">none</span>}</td>
              <td>{attempt.failureCode ? <code>{attempt.failureCode}</code> : <span className="quiet">—</span>}</td>
              <td>{attempt.createdAt}</td>
              <td>{attempt.updatedAt}</td>
              <td><code>{shortDigest(attempt.environment.digest)}</code></td>
              <td>plan <code>{shortDigest(attempt.planDigest)}</code><div className="quiet">spec <code>{shortDigest(attempt.runSpecDigest)}</code></div></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function RequestSection({
  request,
  loadStream,
}: {
  request: VerificationRequestView;
  loadStream?: StreamLoader;
}) {
  return (
    <article className="verification-panel__request" data-request-id={request.requestId} data-stale={request.stale ? "true" : "false"}>
      <h3>Request <code>{request.requestId}</code></h3>
      {request.stale && (
        <p className="verification-panel__warning" role="status" data-warning="stale">
          The active gate selection comes from an earlier attempt than the latest one. Later
          attempts are historical until an explicit re-run creates a new request.
        </p>
      )}
      <dl className="verification-panel__detail">
        <div><dt>Request digest</dt><dd><code>{request.requestDigest}</code></dd></div>
        <div><dt>Profile</dt><dd><code>{request.profileId}</code> v{request.profileVersion} · <code>{shortDigest(request.profileDigest)}</code></dd></div>
        <div><dt>Policy</dt><dd><code>{request.policyId}</code> v{request.policyVersion} · <code>{shortDigest(request.policyDigest)}</code></dd></div>
        <div>
          <dt>Environment</dt>
          <dd>
            <code>{request.environment.adapter}</code> · <code>{request.environment.platform}</code> · image <code>{request.environment.imageDigest}</code> · network {request.environment.networkMode} · {request.environment.toolchainVersion}
          </dd>
        </div>
        <div><dt>Revision</dt><dd>{request.source.repository} · base <code>{request.source.baseSha}</code> · head <code>{request.source.headSha}</code></dd></div>
        <div>
          <dt>Revision artifact</dt>
          <dd>
            {request.source.revisionArtifact ? (
              <><code>{request.source.revisionArtifact.digest}</code> ({request.source.revisionArtifact.sizeBytes} B, {request.source.revisionArtifact.mediaType})</>
            ) : (
              <span className="quiet">none</span>
            )}
          </dd>
        </div>
        <div><dt>Comparison</dt><dd>{request.comparisonId ? <><code>{request.comparisonId}</code> · <code>{shortDigest(request.comparisonContentSha)}</code></> : <span className="quiet">none</span>}</dd></div>
        <div><dt>Limits</dt><dd>wall {request.limits.wallTimeSeconds}s · cpu {request.limits.cpuSeconds}s · memory {request.limits.memoryBytes} B · pids {request.limits.maxPids} · output {request.limits.outputBytes} B</dd></div>
        <div><dt>Deadline</dt><dd>{request.deadline}</dd></div>
        <div><dt>Claims</dt><dd>{request.claims.length} claim(s); proposals are protected template selections only</dd></div>
      </dl>

      <h4>Attempt history</h4>
      <AttemptTable attempts={request.attempts} />

      <h4>Executable evidence</h4>
      <p className="quiet">Check status only. A passing repository-wide check does not imply branch or semantic coverage.</p>
      <EvidenceTable evidence={request.evidence} loadStream={loadStream} />

      <h4>Claim-support assessments</h4>
      <p className="quiet">Whether evidence supports or contradicts each claim. A contradicted defect claim does not prove defect absence.</p>
      <AssessmentList assessments={request.assessments} />

      <h4>Protected gate decisions</h4>
      <p className="quiet">Scoped machine gates over named protected requirements and publication policy. They never accept semantic behavior or replace human review.</p>
      <DecisionList decisions={request.decisions} selected={request.selectedDecisions} />
    </article>
  );
}

export interface VerificationPanelProps {
  view: VerificationView | undefined;
  loading?: boolean;
  error?: unknown;
  onCancel?: () => void;
  cancelPending?: boolean;
  cancelError?: unknown;
  loadStream?: StreamLoader;
}

export function hasLiveAttempt(view: VerificationView | undefined): boolean {
  return Boolean(
    view?.requests.some((request) => request.attempts.some((attempt) => !attempt.isTerminal)),
  );
}

export function VerificationPanel({
  view,
  loading = false,
  error,
  onCancel,
  cancelPending = false,
  cancelError,
  loadStream,
}: VerificationPanelProps) {
  let body;
  if (error) {
    body = (
      <div className="behavior-review__state" role="alert">
        <strong>Verification records unavailable.</strong>
        <p>{error instanceof Error ? error.message : "Unable to load verification."}</p>
      </div>
    );
  } else if (loading || !view) {
    body = <p className="behavior-review__state quiet" role="status">Loading verification…</p>;
  } else {
    const blocked = view.stepOutput.blocked_scopes;
    const live = hasLiveAttempt(view);
    body = (
      <>
        <div
          className={`verification-panel__banner verification-panel__banner--${view.state}`}
          data-gate-effect={view.gateEffect}
          data-verification-mode={view.mode}
          data-verification-state={view.state}
          role="status"
        >
          <strong>{VIEW_STATE_LABELS[view.state]}</strong>
          <span>{MODE_LABELS[view.mode]}</span>
          <span data-gate-effect-label={view.gateEffect}>{GATE_EFFECT_LABELS[view.gateEffect]}</span>
          <span data-sandbox-ready={view.sandboxReady ? "true" : "false"}>
            {view.sandboxReady ? "Sandbox ready" : `Sandbox unavailable: ${view.sandboxUnavailabilityReason ?? "reason not recorded"}`}
          </span>
          <span>Graphical DRAKON {view.graphicalDrakonEnabled ? "enabled" : "disabled"} (records identical either way)</span>
          <span data-authority={view.authority}>Authority: evidence only — not semantic truth, defect absence, merge safety, or human acceptance</span>
          {view.stepStatus && <span>Step status: {view.stepStatus} · step output: {view.stepOutput.status}</span>}
          {view.stepOutput.status === "unsupported" || view.stepOutput.status === "infrastructure_error" ? (
            <span data-step-failure={view.stepOutput.status}>No checks ran: {view.stepOutput.status.replace("_", " ")}. No protected gate decision exists for this run.</span>
          ) : null}
          {blocked.length > 0 && (
            <span className="verification-panel__warning" data-blocked-scopes={blocked.join(" ")}>
              Blocked scopes: {blocked.map((scope) => <code key={scope}>{scope} </code>)}
            </span>
          )}
          {view.decisionDigest && <span>Decision digest <code>{view.decisionDigest}</code></span>}
          {onCancel && (
            <Button
              isDisabled={!live || cancelPending}
              isPending={cancelPending}
              onClick={onCancel}
              size="small"
              title={live ? "Persist cancellation intent, then end the sandbox process tree" : "No live verification attempt"}
              type="button"
              variant="secondary"
            >
              {cancelPending ? "Cancelling…" : "Cancel verification"}
            </Button>
          )}
          {cancelError ? <span role="alert">{cancelError instanceof Error ? cancelError.message : "Cancellation failed."}</span> : null}
        </div>

        {view.requests.length === 0 && (
          <p className="quiet" data-no-records="true">
            No verification request was recorded for this run.
          </p>
        )}
        {view.requests.map((request) => (
          <RequestSection key={request.requestId} loadStream={loadStream} request={request} />
        ))}

        <h4>Human review decision</h4>
        {view.humanDecision ? (
          <p data-human-decision={view.humanDecision.decision}>
            Recorded separately: <strong>{view.humanDecision.decision}</strong> on attention request <code>{view.humanDecision.attentionRequestId}</code>.
          </p>
        ) : (
          <p className="quiet" data-human-decision="none">No human decision recorded. It is never derived from the layers above.</p>
        )}

        <h4>Behavior change provenance</h4>
        {view.provenance.length === 0 ? (
          <p className="quiet">No change provenance recorded.</p>
        ) : (
          <ul className="verification-panel__records">
            {view.provenance.map((item) => (
              <li data-comparability={item.comparability} data-item-id={item.itemId} key={item.digest}>
                comparison <code>{item.comparisonId}</code> · item <code>{item.itemId}</code> · {item.commands.length} command(s) · comparability {item.comparability}
                {item.replacementUsed && (
                  <span className="verification-panel__warning" data-warning="replacement"> · exceptional replacement used: comparability lowered</span>
                )}
                <div className="quiet">
                  {item.baseRevision ? <>base <code>{shortDigest(item.baseRevision)}</code> · </> : null}
                  {item.targetRevision ? <>target <code>{shortDigest(item.targetRevision)}</code> · </> : null}
                  digest <code>{shortDigest(item.digest)}</code>
                </div>
              </li>
            ))}
          </ul>
        )}

        <h4>Deterministic text projection</h4>
        {view.textProjections.length === 0 ? (
          <p className="quiet">No text projection (no behavior revision to project).</p>
        ) : (
          view.textProjections.map((projection) => (
            <pre
              className="verification-panel__text"
              data-behavior-revision={projection.behaviorRevision}
              data-format={projection.format}
              key={`${projection.requestId}:${projection.itemId}`}
            >
              {projection.content}
            </pre>
          ))
        )}
      </>
    );
  }

  return (
    <Card className="content-card verification-panel" padding="spacious">
      <SectionHeader title="Verification" />
      {body}
    </Card>
  );
}
