import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { EventSchema, type RunEvent } from "../api/schemas";

export type RunEventsConnectionState =
  | "connecting"
  | "live"
  | "reconnecting"
  | "complete"
  | "unavailable";

const TERMINAL_STATUSES = new Set([
  "complete",
  "completed",
  "succeeded",
  "failed",
  "error",
  "cancelled",
  "canceled",
]);
const TERMINAL_EVENT_TYPES = new Set(["run_completed", "run_failed"]);
const BEHAVIOR_COMPARISON_EVENT_TYPE = "behavior_comparison_recorded";

export function isTerminalRunStatus(status?: string) {
  return status ? TERMINAL_STATUSES.has(status.toLowerCase()) : false;
}

export function mergeRunEvents(
  current: RunEvent[] | undefined,
  incoming: RunEvent[],
): RunEvent[] {
  const bySequence = new Map<number, RunEvent>();
  for (const event of current ?? []) bySequence.set(event.seq, event);
  for (const event of incoming) bySequence.set(event.seq, event);
  return [...bySequence.values()].sort((left, right) => left.seq - right.seq);
}

export function useRunEvents(runId: string, runStatus?: string): RunEventsConnectionState {
  const queryClient = useQueryClient();
  const terminal = isTerminalRunStatus(runStatus);
  const [connectionState, setConnectionState] = useState<RunEventsConnectionState>(
    terminal ? "complete" : "connecting",
  );

  useEffect(() => {
    let disposed = false;
    let terminalEventReceived = false;
    let reconnectAttempt = 0;
    let reconnectTimer: number | undefined;
    let socket: WebSocket | undefined;
    const eventQueryKey = ["run", runId, "events"] as const;

    if (terminal) {
      setConnectionState("complete");
      return;
    }

    if (typeof WebSocket === "undefined") {
      setConnectionState("unavailable");
      return;
    }

    function scheduleReconnect() {
      if (disposed || terminalEventReceived || reconnectTimer !== undefined) return;
      setConnectionState("reconnecting");
      const delay = Math.min(500 * 2 ** reconnectAttempt, 5_000);
      reconnectAttempt += 1;
      reconnectTimer = window.setTimeout(() => {
        reconnectTimer = undefined;
        connect();
      }, delay);
    }

    function connect() {
      if (disposed || terminalEventReceived) return;

      const cachedEvents = queryClient.getQueryData<RunEvent[]>(eventQueryKey) ?? [];
      const highestSequence = cachedEvents.reduce(
        (highest, event) => Math.max(highest, event.seq),
        0,
      );
      const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
      const url = `${protocol}//${window.location.host}/api/runs/${encodeURIComponent(runId)}/events?after_seq=${highestSequence}`;

      setConnectionState(reconnectAttempt === 0 ? "connecting" : "reconnecting");

      let nextSocket: WebSocket;
      try {
        nextSocket = new WebSocket(url);
      } catch {
        scheduleReconnect();
        return;
      }
      socket = nextSocket;

      nextSocket.onopen = () => {
        if (disposed || socket !== nextSocket) return;
        reconnectAttempt = 0;
        setConnectionState("live");
      };

      nextSocket.onmessage = (message) => {
        if (disposed || socket !== nextSocket || typeof message.data !== "string") return;

        let decoded: unknown;
        try {
          decoded = JSON.parse(message.data);
        } catch {
          return;
        }

        const parsed = EventSchema.safeParse(decoded);
        if (!parsed.success) return;

        queryClient.setQueryData<RunEvent[]>(eventQueryKey, (current) =>
          mergeRunEvents(current, [parsed.data]),
        );
        void queryClient.invalidateQueries({ queryKey: ["run", runId], exact: true });

        const eventType = (parsed.data.type ?? parsed.data.event_type)?.toLowerCase();
        const terminalEvent = Boolean(eventType && TERMINAL_EVENT_TYPES.has(eventType));
        if (eventType === BEHAVIOR_COMPARISON_EVENT_TYPE || terminalEvent) {
          void queryClient.invalidateQueries({
            queryKey: ["run", runId, "behavior-comparison"],
            exact: true,
          });
        }
        if (terminalEvent) {
          terminalEventReceived = true;
          setConnectionState("complete");
          nextSocket.close(1000, "Run complete");
        }
      };

      nextSocket.onerror = () => {
        if (disposed || terminalEventReceived || socket !== nextSocket) return;
        setConnectionState("reconnecting");
        nextSocket.close();
      };

      nextSocket.onclose = (event) => {
        if (socket === nextSocket) socket = undefined;
        if (disposed || terminalEventReceived) return;
        if (event.code === 1000) {
          terminalEventReceived = true;
          setConnectionState("complete");
          return;
        }
        scheduleReconnect();
      };
    }

    // Deferring the initial connection lets StrictMode's setup/cleanup probe cancel it.
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = undefined;
      connect();
    }, 0);

    return () => {
      disposed = true;
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
      if (socket) {
        socket.onopen = null;
        socket.onmessage = null;
        socket.onerror = null;
        socket.onclose = null;
        socket.close(1000, "Component unmounted");
      }
    };
  }, [queryClient, runId, terminal]);

  return connectionState;
}
