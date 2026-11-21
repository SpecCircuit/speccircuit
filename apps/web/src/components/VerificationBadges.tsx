import type { VerificationTargetMarker } from "../api/schemas";
import { markerStates, stateLabel, stateModifier } from "./verificationOverlay";

/** Exact per-state badges for one marker; one badge per distinct state, never merged. */
export function VerificationBadges({ marker }: { marker: VerificationTargetMarker | null | undefined }) {
  if (!marker) return null;
  const states = markerStates(marker);
  return (
    <span className="behavior-diagram__verification" data-verification-states={states.join(" ")}>
      {states.map((state) => (
        <span
          className={`behavior-diagram__verification-badge behavior-diagram__verification-badge--${stateModifier(state)}`}
          data-verification-state={state}
          key={state}
          title={stateLabel(state)}
        >
          {stateLabel(state)}
        </span>
      ))}
    </span>
  );
}
