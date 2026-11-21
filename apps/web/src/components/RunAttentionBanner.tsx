import { Alert, Dialog } from "@mildford/ui";
import { useState } from "react";
import type { AttentionRequest } from "../api/schemas";
import { AttentionDecisionForm } from "./AttentionDecisionForm";

const REASON_TITLES: Record<string, string> = {
  blast_radius_exceeded: "Blast radius is over the review limit",
};

export function attentionTitle(reason?: string | null): string {
  if (!reason) return "Human decision required";
  return REASON_TITLES[reason] ?? reason.replace(/_/g, " ");
}

function requestKey(request: AttentionRequest, index: number): string {
  return request.request_id ?? request.id ?? String(index);
}

export function attentionDialogTitle(request: AttentionRequest): string {
  return `Human decision required · ${attentionTitle(request.reason)}`;
}

export function attentionDialogDescription(request: AttentionRequest): string {
  return request.rationale ?? request.message ?? "This run is paused until you decide how to continue.";
}

/**
 * What the decision modal holds. Kept apart from the overlay because the Mildford `Dialog`
 * renders through a client-only portal, so server markup (and the SSR tests) never contains it.
 */
export function AttentionDialogBody({
  request,
  onDecided,
}: {
  request: AttentionRequest;
  onDecided: () => void;
}) {
  return (
    <>
      <p className="quiet">
        Nothing runs, and nothing is spent, until you choose. If you close this, the
        decision stays open in the attention queue.
      </p>
      <AttentionDecisionForm onDecided={onDecided} request={request} />
    </>
  );
}

/** Says why a paused run is waiting; the decision is taken in a modal on the run page. */
export function RunAttentionBanner({
  requests,
  onDecided,
  initiallyDismissed = [],
}: {
  requests: AttentionRequest[];
  onDecided?: () => void;
  initiallyDismissed?: string[];
}) {
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(
    () => new Set(initiallyDismissed),
  );
  const [decided, setDecided] = useState<ReadonlySet<string>>(() => new Set());
  const undecided = requests.filter((request, index) => !decided.has(requestKey(request, index)));
  const pending = undecided.find(
    (request) => !dismissed.has(requestKey(request, requests.indexOf(request))),
  );
  const pendingKey = pending ? requestKey(pending, requests.indexOf(pending)) : "";

  if (requests.length > 0 && undecided.length === 0) {
    // The run and attention list refresh after a decision; until then, say it was taken.
    return (
      <Alert className="run-attention" title="Decision recorded" tone="info">
        The run continues from where it paused.
      </Alert>
    );
  }

  return (
    <>
      <Alert className="run-attention" title="Human decision required" tone="warning">
        {pending ? (
          <>This run is paused until you decide how to continue.</>
        ) : (
          <>
            This run is paused until someone decides how to continue. Decide in the{" "}
            <a href="#/attention">attention queue</a>.
          </>
        )}
      </Alert>
      {pending && (
        <Dialog
          className="attention-dialog"
          closeLabel="Close and decide later in the attention queue"
          description={attentionDialogDescription(pending)}
          onOpenChange={(open) => {
            if (!open) {
              setDismissed((current) => new Set(current).add(pendingKey));
            }
          }}
          isOpen
          title={attentionDialogTitle(pending)}
        >
          <AttentionDialogBody
            onDecided={() => {
              setDecided((current) => new Set(current).add(pendingKey));
              onDecided?.();
            }}
            request={pending}
          />
        </Dialog>
      )}
    </>
  );
}
