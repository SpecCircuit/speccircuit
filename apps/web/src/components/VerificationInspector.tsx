import type {
  BehaviorStep,
  VerificationEvidenceSummary,
  VerificationOverlay,
  VerificationTargetMarker,
} from "../api/schemas";
import { VerificationBadges } from "./VerificationBadges";
import {
  CHECK_STATE_LABELS,
  CLAIM_STATE_LABELS,
  GATE_STATE_LABELS,
  stateLabel,
  type VerificationIndex,
} from "./verificationOverlay";

/**
 * Read-only evidence inspector. It keeps the four layers apart on purpose: source
 * grounding (analyzer citations), executable evidence (check status), claim-support
 * assessment (with provenance), protected gate status, and the human review decision.
 * Everything rendered is escaped by React; identities are digests and IDs, never paths.
 */
export interface VerificationInspectorProps {
  overlay: VerificationOverlay;
  index: VerificationIndex;
  step: BehaviorStep | undefined;
  /** Optional full evidence records for identity detail; the overlay alone suffices. */
  evidence?: VerificationEvidenceSummary[];
}

function shortDigest(digest: string): string {
  return `${digest.slice(0, 12)}…`;
}

function Flags({ missing, truncated }: { missing: boolean; truncated: boolean }) {
  if (!missing && !truncated) return null;
  return (
    <>
      {missing && <span className="behavior-diagram__flag" data-flag="missing">{stateLabel("evidence:missing")}</span>}
      {truncated && <span className="behavior-diagram__flag" data-flag="truncated">{stateLabel("evidence:truncated")}</span>}
    </>
  );
}

function EvidenceRows({
  marker,
  records,
}: {
  marker: VerificationTargetMarker | null | undefined;
  records: Map<string, VerificationEvidenceSummary>;
}) {
  if (!marker || marker.evidence.length === 0) {
    return <p className="quiet">No executable evidence is bound to this target.</p>;
  }
  return (
    <ul className="behavior-diagram__evidence-list">
      {marker.evidence.map((item) => {
        const record = records.get(item.evidenceId);
        return (
          <li data-check-status={item.status} data-evidence-id={item.evidenceId} key={item.evidenceId}>
            <strong>{CHECK_STATE_LABELS[item.status]}</strong>
            {" · "}
            <code>{item.templateId}</code>
            {record ? ` v${record.templateVersion}` : ""}
            {" · "}
            {item.checkKind}
            {" · check "}
            <code>{item.checkId}</code>
            {" · evidence "}
            <code>{shortDigest(item.digest)}</code>
            <Flags missing={item.missing} truncated={item.truncated} />
            {record && (
              <dl className="behavior-diagram__detail-list">
                <div><dt>Attempt</dt><dd><code>{record.attemptId}</code> #{record.attemptNumber}</dd></div>
                <div><dt>Environment</dt><dd><code>{record.environment.adapter}</code> · <code>{record.environment.platform}</code> · image <code>{shortDigest(record.environment.imageDigest.slice(7))}</code> · network {record.environment.networkMode}</dd></div>
                <div><dt>Profile / policy</dt><dd>profile <code>{shortDigest(record.profileDigest)}</code> · policy <code>{shortDigest(record.policyDigest)}</code></dd></div>
                <div><dt>Rationale</dt><dd>{record.rationaleCodes.length > 0 ? record.rationaleCodes.join(", ") : "None recorded"}</dd></div>
                <div><dt>Output</dt><dd>{record.stdoutTruncated || record.stderrTruncated ? "Captured output was truncated" : "Captured within bounds"} (not shown here)</dd></div>
              </dl>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function AssessmentRows({ marker }: { marker: VerificationTargetMarker | null | undefined }) {
  if (!marker || marker.assessments.length === 0) {
    return <p className="quiet">No claim-support assessment is bound to this target.</p>;
  }
  return (
    <ul className="behavior-diagram__evidence-list">
      {marker.assessments.map((item) => (
        <li data-assessment-id={item.assessmentId} data-claim-status={item.status} key={item.assessmentId}>
          <strong>{CLAIM_STATE_LABELS[item.status]}</strong>
          {" · "}
          {item.claimKind} claim <code>{item.claimId}</code>
          {" · assessment "}
          <code>{shortDigest(item.digest)}</code>
        </li>
      ))}
    </ul>
  );
}

export function VerificationInspector({ overlay, index, step, evidence = [] }: VerificationInspectorProps) {
  const records = new Map(evidence.map((item) => [item.evidenceId, item]));
  const stepMarker = step ? index.byStep.get(step.id) : undefined;
  const branchMarkers = step?.type === "decision"
    ? (["yes", "no"] as const).map((branch) => ({ branch, marker: index.byBranch.get(`${step.id}:${branch}`) }))
    : [];
  return (
    <section className="behavior-diagram__verification-inspector" data-behavior-revision={overlay.behaviorRevision}>
      <h4>Verification</h4>
      <p className="quiet">
        Evidence only. Nothing below asserts semantic correctness, defect absence, or acceptance.
        Behavior revision <code>{shortDigest(overlay.behaviorRevision)}</code>
        {overlay.requestId ? <> · request <code>{overlay.requestId}</code></> : null}
      </p>

      <h5>Source grounding</h5>
      {step && step.sourceRefs.length > 0 ? (
        <ul>
          {step.sourceRefs.map((ref) => (
            <li key={`${ref.repoRelativePath}:${ref.startLine ?? ""}:${ref.role}`}>
              <code>{ref.repoRelativePath}{ref.startLine === null ? "" : `:${ref.startLine}`}</code> · {ref.role} · revision <code>{shortDigest(ref.revision)}</code>
            </li>
          ))}
        </ul>
      ) : <p className="quiet">No analyzer citation on the selected step.</p>}

      <h5>Executable evidence</h5>
      {step ? <EvidenceRows marker={stepMarker} records={records} /> : <p className="quiet">Select a step.</p>}
      {branchMarkers.map(({ branch, marker }) => (
        <div data-branch={branch} key={branch}>
          <h6>{branch === "yes" ? "Yes" : "No"} branch</h6>
          <EvidenceRows marker={marker} records={records} />
          <AssessmentRows marker={marker} />
        </div>
      ))}

      <h5>Claim-support assessment</h5>
      {step ? <AssessmentRows marker={stepMarker} /> : <p className="quiet">Select a step.</p>}

      <h5>Behavior-level and general records</h5>
      {index.behavior ? (
        <div data-scope="behavior">
          <p>Behavior-level records: <VerificationBadges marker={index.behavior} /></p>
          <EvidenceRows marker={index.behavior} records={records} />
          <AssessmentRows marker={index.behavior} />
        </div>
      ) : <p className="quiet">No behavior-level records.</p>}
      {index.general ? (
        <div data-scope="general">
          <p>Unmapped repository-wide records (no branch or step coverage is implied): <VerificationBadges marker={index.general} /></p>
          <EvidenceRows marker={index.general} records={records} />
          <AssessmentRows marker={index.general} />
        </div>
      ) : <p className="quiet">No unmapped records.</p>}

      <h5>Protected gate status</h5>
      {overlay.gates.length > 0 ? (
        <ul className="behavior-diagram__evidence-list">
          {overlay.gates.map((gate) => (
            <li data-gate-scope={gate.scopeKey} data-gate-status={gate.status} key={gate.decisionId}>
              <strong>{GATE_STATE_LABELS[gate.status]}</strong> · scope <code>{gate.scopeKey}</code> · decision <code>{shortDigest(gate.digest)}</code>
            </li>
          ))}
        </ul>
      ) : <p className="quiet">No scoped gate decision recorded.</p>}

      <h5>Human review decision</h5>
      {overlay.humanDecision ? (
        <p data-human-decision={overlay.humanDecision.decision}>
          Recorded separately: <strong>{overlay.humanDecision.decision}</strong> on attention request <code>{overlay.humanDecision.attentionRequestId}</code>.
        </p>
      ) : <p className="quiet" data-human-decision="none">None recorded. Machine gate status never substitutes for it.</p>}
    </section>
  );
}
