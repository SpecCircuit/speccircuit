import { Button, TextArea } from "@mildford/ui";
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type AttentionDecision } from "../api/client";
import type { AttentionRequest } from "../api/schemas";
import { ApiState } from "./ApiState";

/** The resume / adjust / abort controls for one open attention request. */
export function AttentionDecisionForm({
  request,
  onDecided,
}: {
  request: AttentionRequest;
  onDecided?: () => void;
}) {
  const queryClient = useQueryClient();
  const [adjustment, setAdjustment] = useState("");
  const requestId = request.request_id ?? request.id;
  const decision = useMutation({
    mutationFn: ({ value, adjustment }: { value: AttentionDecision; adjustment?: string }) =>
      api.decideAttention(requestId ?? "", value, adjustment),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["attention"] });
      onDecided?.();
    },
  });
  const adjustedInstruction = adjustment.trim();

  return (
    <>
      <TextArea
        label="Adjustment for “Resume with adjustment”"
        onChange={(event) => setAdjustment(event.target.value)}
        placeholder="Add conditions or revised instructions"
        rows={2}
        value={adjustment}
      />
      <div className="button-row">
        <Button
          isDisabled={!requestId || decision.isPending}
          onClick={() => decision.mutate({ value: "resume" })}
          variant="primary"
        >
          Resume
        </Button>
        <Button
          isDisabled={!requestId || !adjustedInstruction || decision.isPending}
          onClick={() => decision.mutate({ value: "adjust", adjustment: adjustedInstruction })}
          variant="secondary"
        >
          Resume with adjustment
        </Button>
        <Button
          isDisabled={!requestId || decision.isPending}
          onClick={() => decision.mutate({ value: "abort" })}
          variant="danger"
        >
          Abort
        </Button>
      </div>
      {decision.isError && <ApiState error={decision.error} label="Decision failed" />}
    </>
  );
}
