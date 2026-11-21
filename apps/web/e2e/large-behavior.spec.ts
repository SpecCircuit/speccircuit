import { expect, test } from "@playwright/test";
import { applyTransaction, createProject, openBehavior, panel, readBaseline, revisionBody, stepButton } from "./support/program";

const STEPS = 120;

test("a 120-step behavior renders, scrolls, and takes a correction on its last step", async ({ page, request }, testInfo) => {
  const project = await createProject(request, testInfo, await readBaseline(request));
  // Grow the one-step demo behavior to 120 steps through the API (one transaction).
  await applyTransaction(request, project, {
    transactionId: "tx_e2e_grow",
    baseRevision: project.revision,
    targetPointer: "desired",
    commands: Array.from({ length: STEPS - 1 }, (_, index) => ({
      type: "insert_step",
      commandId: `c${index + 1}`,
      sequence: { kind: "behavior_body" },
      index: index + 1,
      step: { type: "action", title: `Generated step ${index + 2}` },
    })),
  });
  await openBehavior(page, project);
  await expect(page.locator("[data-step-id]")).toHaveCount(STEPS);

  await page.getByRole("button", { name: "Edit desired" }).click();
  // One insertion point before every step and one after the last.
  await expect(page.locator('button[data-editing="enabled"]')).toHaveCount(STEPS + 1);

  // The last step is far outside the viewport; a real click on it has to scroll there.
  const last = stepButton(page, `Generated step ${STEPS}`);
  await last.click();
  const gestures = panel(page, "gestures");
  await gestures.getByRole("textbox", { name: "Title", exact: true }).fill("Return the total");
  await gestures.getByRole("button", { name: "Change", exact: true }).click();
  await page.getByRole("button", { name: `Insert a step in the behavior body at position ${STEPS + 1}`, exact: true }).click();
  const insert = gestures.getByRole("form", { name: "Insert a step" });
  await insert.getByLabel("Title", { exact: true }).fill("Close the audit record");
  await insert.getByRole("button", { name: "Add to draft" }).click();

  const draft = panel(page, "draft");
  await expect(draft.locator("[data-command-type]")).toHaveCount(2);
  await draft.getByRole("button", { name: "Validate with the API" }).click();
  await expect(draft.getByRole("status")).toContainText("Valid (not committed)");
  await draft.getByRole("button", { name: "Commit", exact: true }).click();
  await expect(draft).toHaveCount(0);

  await expect(page.locator("[data-step-id]")).toHaveCount(STEPS + 1);
  const history = await request.get(`/api/projects/${project.projectId}/behaviors/${project.behaviorId}/history`);
  const desired = ((await history.json()) as { pointers: Array<{ revision: string } | null> }).pointers[1]!.revision;
  const stored = await revisionBody(request, project, desired);
  expect(stored.body.slice(-2).map((step) => step.title)).toEqual(["Return the total", "Close the audit record"]);
});
