import { SegmentedNavigation } from "@mildford/ui";

export type ListView = "prs" | "runs";

const VIEWS = [
  ["prs", "Pull requests", "#/prs"],
  ["runs", "Runs", "#/runs"],
] as const;

/**
 * Switches the landing page between one row per pull request and one row per
 * run. Each view is its own route, so a chosen view survives a reload and can
 * be linked to.
 */
export function ViewToggle({ active }: { active: ListView }) {
  return (
    <SegmentedNavigation
      items={VIEWS.map(([view, label, href]) => ({ label, href, isCurrent: view === active }))}
      label="List view"
    />
  );
}
