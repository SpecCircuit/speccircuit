import { Alert, EmptyState as MildfordEmptyState } from "@mildford/ui";

interface ApiStateProps {
  error: unknown;
  label?: string;
}

export function ApiState({ error, label = "API unavailable" }: ApiStateProps) {
  const detail = error instanceof Error ? error.message : "Unable to load this view.";
  return (
    <Alert className="api-state" title={label} tone="error">
      {detail} The page will retry automatically.
    </Alert>
  );
}

export function EmptyState({ children }: { children: string }) {
  return <MildfordEmptyState title={children} />;
}
