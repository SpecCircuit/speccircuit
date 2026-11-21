import { Badge, type BadgeTone } from "@mildford/ui";

export function StatusBadge({ status }: { status?: string }) {
  const normalized = (status || "unknown").toLowerCase();
  let tone: BadgeTone = "info";

  if (["completed", "complete", "succeeded", "success", "ok", "approved"].includes(normalized)) {
    tone = "success";
  } else if (["failed", "rejected", "error", "critical", "high", "offline", "unavailable", "aborted", "cancelled"].includes(normalized)) {
    tone = "error";
  } else if (["paused", "waiting", "attention", "pending", "warning", "medium"].includes(normalized)) {
    tone = "warning";
  } else if (["skipped", "unknown", "neutral"].includes(normalized)) {
    tone = "neutral";
  } else if (["low", "informational"].includes(normalized)) {
    tone = "accent";
  }

  return <Badge tone={tone}>{status || "unknown"}</Badge>;
}
