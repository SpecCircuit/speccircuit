import { expect, test } from "@playwright/test";
import {
  DEMO_STEP_TITLE,
  createProject,
  openBehavior,
  panel,
  pointerRevision,
  readBaseline,
  recordReconciliation,
  short,
} from "./support/program";

const NOTE = "Unresolved reconciliation ambiguity affects 1 steps of this behavior.";

test("open ambiguity is marked on the diagram and cleared only by a recorded human decision", async ({ page, request }, testInfo) => {
  const baseline = await readBaseline(request);
  const project = await createProject(request, testInfo, baseline);
  await openBehavior(page, project);
  // Before any later review there is nothing to reconcile and nothing is marked.
  await expect(page.locator('[data-ambiguity="open"]')).toHaveCount(0);
  await expect(panel(page, "reconciliation")).toContainText("No reconciliation recorded.");

  // A later review analyzed the same behavior under a new identity and a new title.
  await recordReconciliation(request, project, baseline.renameReview);
  await page.reload();

  await expect(page.getByRole("note").filter({ hasText: NOTE })).toBeVisible();
  const step = page.locator(`[data-step-id="${project.stepId}"]`);
  await expect(step).toHaveAttribute("data-ambiguity", "open");
  await expect(step).toContainText("Unresolved reconciliation ambiguity");
  const candidate = panel(page, "reconciliation").locator('[data-candidate-kind="rename"]');
  await expect(candidate).toHaveAttribute("data-candidate-status", "ambiguous");
  await expect(candidate).toContainText("Ambiguous — needs a human decision");
  await expect(candidate).toContainText("confidence 65/100 · title_similar, structure_similar, source_path_overlap");
  // The product chose nothing by itself: the pointer has not moved.
  expect(await pointerRevision(request, project, "current")).toBe(project.revision);

  // The project page reports the same ambiguity, read-only.
  await page.goto(`/#/projects/${project.projectId}`);
  const overview = panel(page, "reconciliation").locator('[data-candidate-kind="rename"]');
  await expect(overview).toContainText("Ambiguous — needs a human decision");
  await expect(overview.getByRole("button", { name: "Record decision" })).toHaveCount(0);

  await openBehavior(page, project);
  await candidate.getByLabel("Decision").selectOption({ label: "Dismiss" });
  await candidate.getByLabel("Rationale").fill("A different behavior with a similar name");
  await candidate.getByRole("button", { name: "Record decision" }).click();

  await expect(candidate).toHaveAttribute("data-candidate-status", "dismissed");
  await expect(candidate).toContainText("Dismissed by a human");
  await expect(page.locator('[data-ambiguity="open"]')).toHaveCount(0);
  await expect(candidate.getByRole("button", { name: "Record decision" })).toHaveCount(0);
  expect(await pointerRevision(request, project, "current")).toBe(project.revision);
  // The decision is stored, not client state.
  await page.reload();
  await expect(candidate).toHaveAttribute("data-candidate-status", "dismissed");
});

test("accepting a rename candidate promotes the analyzed behavior with lineage to the old revision", async ({ page, request }, testInfo) => {
  const baseline = await readBaseline(request);
  const project = await createProject(request, testInfo, baseline);
  await recordReconciliation(request, project, baseline.renameReview);
  await openBehavior(page, project);
  const candidate = panel(page, "reconciliation").locator('[data-candidate-kind="rename"]');

  await candidate.getByLabel("Decision").selectOption({ label: "Accept this match" });
  await candidate.getByLabel("Rationale").fill("Same behavior, renamed");
  await candidate.getByRole("button", { name: "Record decision" }).click();

  await expect(candidate).toHaveAttribute("data-candidate-status", "resolved");
  await expect(candidate).toContainText("Resolved by a human");
  await expect(page.locator('[data-ambiguity="open"]')).toHaveCount(0);
  const accepted = await pointerRevision(request, project, "current");
  expect(accepted).not.toBe(project.revision);
  const history = panel(page, "history");
  await expect(history.locator('[data-pointer="current"]')).toContainText(`${short(accepted!)} (version 2)`);
  // The new revision is a promotion made from the editor, with the old revision as its parent.
  const revision = history.locator(`[data-revision="${accepted}"]`);
  await expect(revision).toHaveAttribute("data-origin", "promotion");
  await expect(revision).toContainText(`via drakon · parent ${short(project.revision)}`);
  await expect(history.locator(`[data-revision="${project.revision}"]`)).toBeVisible();
  // Same behavior identity, so the page did not move and the step is still there.
  await page.getByRole("button", { name: "Accepted current" }).click();
  await expect(page.locator("[data-step-id] strong")).toHaveText([DEMO_STEP_TITLE]);
});
