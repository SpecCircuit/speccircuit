import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import {
  DEMO_STEP_TITLE,
  applyTransaction,
  createProject,
  openBehavior,
  panel,
  pointerRevision,
  readBaseline,
  revisionBody,
  short,
  stepButton,
  type TestProject,
} from "./support/program";

const BROWSER_TITLE = "Return the stored total";
const OTHER_DESCRIPTION = "Totals come from stored line items.";

/** Starts a draft in the browser, then moves `desired` from outside, as a colleague would. */
async function draftThenConcurrentChange(page: Page, request: APIRequestContext, project: TestProject): Promise<string> {
  await openBehavior(page, project);
  await page.getByRole("button", { name: "Edit desired" }).click();
  await stepButton(page, DEMO_STEP_TITLE).click();
  const edit = panel(page, "gestures").getByRole("group", { name: `Edit step ${project.stepId}` });
  await edit.getByLabel("Title", { exact: true }).fill(BROWSER_TITLE);
  await edit.getByRole("button", { name: "Change", exact: true }).click();
  await expect(panel(page, "draft").locator("[data-command-type]")).toHaveCount(1);
  return applyTransaction(request, project, {
    transactionId: "tx_e2e_concurrent",
    baseRevision: project.revision,
    targetPointer: "desired",
    commands: [{ type: "update_behavior", commandId: "c1", patch: { description: OTHER_DESCRIPTION } }],
  });
}

test("a stale draft shows a conflict, merges nothing, and can be re-validated on the latest revision", async ({ page, request }, testInfo) => {
  const project = await createProject(request, testInfo, await readBaseline(request));
  const theirs = await draftThenConcurrentChange(page, request, project);
  const draft = panel(page, "draft");

  await draft.getByRole("button", { name: "Validate with the API" }).click();

  const conflict = panel(page, "conflict");
  await expect(conflict).toBeVisible();
  await expect(conflict).toContainText("Nothing was applied and nothing is merged automatically");
  await expect(draft.getByRole("alert")).toHaveText("The pointer moved since this draft started (stale base).");
  await expect(draft.getByRole("button", { name: "Commit", exact: true })).toBeDisabled();
  // The colleague's revision is still the desired one; the draft changed nothing.
  expect(await pointerRevision(request, project, "desired")).toBe(theirs);

  await conflict.getByRole("button", { name: "Reload latest and re-validate draft" }).click();
  await expect(conflict).toHaveCount(0);
  // The same gesture is now a draft against the colleague's revision, still uncommitted.
  await expect(draft).toContainText(`Base revision ${short(theirs)} · 1 commands`);
  await expect(page.getByText(OTHER_DESCRIPTION)).toBeVisible();
  expect(await pointerRevision(request, project, "desired")).toBe(theirs);

  await draft.getByRole("button", { name: "Validate with the API" }).click();
  await expect(draft.getByRole("status")).toContainText("Valid (not committed)");
  await draft.getByRole("button", { name: "Commit", exact: true }).click();
  await expect(draft).toHaveCount(0);

  // The committed revision builds on theirs: it carries both changes.
  const final = await pointerRevision(request, project, "desired");
  expect(final).not.toBe(theirs);
  const stored = await revisionBody(request, project, final!);
  expect(stored.description).toBe(OTHER_DESCRIPTION);
  expect(stored.body[0].title).toBe(BROWSER_TITLE);
  await expect(stepButton(page, BROWSER_TITLE)).toBeVisible();
  const history = panel(page, "history");
  await expect(history.locator('[data-transaction-status="applied"]')).toHaveCount(2);
  await expect(history.locator('[data-pointer="desired"]')).toContainText(`${short(final!)} (version 2)`);
});

test("discarding a stale draft shows the other change, and the next draft starts from it", async ({ page, request }, testInfo) => {
  const project = await createProject(request, testInfo, await readBaseline(request));
  const theirs = await draftThenConcurrentChange(page, request, project);
  const draft = panel(page, "draft");
  await draft.getByRole("button", { name: "Validate with the API" }).click();
  const conflict = panel(page, "conflict");

  await conflict.getByRole("button", { name: "Discard draft" }).click();

  // Edit mode ends and the page shows the colleague's revision, not the one the draft saw.
  await expect(conflict).toHaveCount(0);
  await expect(draft).toHaveCount(0);
  const history = panel(page, "history");
  await expect(history.locator('[data-transaction-status="applied"]')).toHaveCount(1);
  await expect(history.locator('[data-pointer="desired"]')).toContainText(`${short(theirs)} (version 1)`);
  await expect(page.getByText(OTHER_DESCRIPTION)).toBeVisible();
  expect(await pointerRevision(request, project, "desired")).toBe(theirs);

  // A new draft is bound to that revision, so the same correction now validates.
  await page.getByRole("button", { name: "Edit desired" }).click();
  await expect(draft).toContainText(`Base revision ${short(theirs)} · 0 commands`);
  await stepButton(page, DEMO_STEP_TITLE).click();
  const edit = panel(page, "gestures").getByRole("group", { name: `Edit step ${project.stepId}` });
  await edit.getByLabel("Title", { exact: true }).fill(BROWSER_TITLE);
  await edit.getByRole("button", { name: "Change", exact: true }).click();
  await draft.getByRole("button", { name: "Validate with the API" }).click();
  await expect(draft.getByRole("status")).toContainText("Valid (not committed)");
  await expect(conflict).toHaveCount(0);
});
