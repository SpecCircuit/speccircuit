import type { ReactNode } from "react";
import { AppShell, StatusIndicator } from "@mildford/ui";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";

// Pull requests and runs are two views of the same list, so one nav entry
// covers both; the in-page toggle picks between them.
const NAVIGATION = [
  ["Pull requests", "#/prs", ["/prs", "/runs"]],
  ["Projects", "#/projects", ["/projects"]],
  ["Attention", "#/attention", ["/attention"]],
  ["Cost", "#/cost", ["/cost"]],
] as const;

export function Layout({ route, children }: { route: string; children: ReactNode }) {
  const health = useQuery({
    queryKey: ["health"],
    queryFn: api.health,
    refetchInterval: 15_000,
    retry: 1,
  });

  const healthStatus = health.data?.status ?? (health.isError ? "offline" : "checking");
  const healthState = healthStatus === "ok" ? "online" : healthStatus === "offline" ? "offline" : "busy";

  return (
    <AppShell
      brand={
        <a className="brand" href="#/prs">
          <span className="brand__mark">SC</span>
          <span>
            <strong>SpecCircuit</strong>
            <small>Control plane</small>
          </span>
        </a>
      }
      navigationItems={NAVIGATION.map(([label, href, prefixes]) => ({
        label,
        href,
        isCurrent: prefixes.some((prefix) => route.startsWith(prefix)),
      }))}
      utility={<StatusIndicator announce state={healthState}>API · {healthStatus}</StatusIndicator>}
    >
      <div className="main">
        {children}
        <footer className="credit">
          <a href="https://github.com/SpecCircuit/speccircuit" target="_blank" rel="noreferrer">
            SpecCircuit
          </a>{" "}
          by Anton Nikiforov · Apache-2.0
        </footer>
      </div>
    </AppShell>
  );
}
