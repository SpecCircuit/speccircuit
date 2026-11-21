import { expect, test } from "@playwright/test";
import {
  DEMO_STEP_TITLE,
  createProject,
  openBehavior,
  panel,
  pointerRevision,
  readBaseline,
  revisionBody,
  stepButton,
  tabTo,
} from "./support/program";

test("a correction can be made and committed with the keyboard alone", async ({ page, request }, testInfo) => {
  const project = await createProject(request, testInfo, await readBaseline(request));
  const corrected = "Return the stored total";
  await openBehavior(page, project);
  const draft = panel(page, "draft");
  const gestures = panel(page, "gestures");

  // Every control below is reached with Tab and operated with Enter or Space; no pointer.
  await tabTo(page, page.getByRole("button", { name: "Edit desired" }));
  await page.keyboard.press("Enter");
  await expect(draft).toBeVisible();

  await tabTo(page, stepButton(page, DEMO_STEP_TITLE));
  await page.keyboard.press("Enter");
  const title = gestures.getByRole("group", { name: `Edit step ${project.stepId}` }).getByLabel("Title", { exact: true });
  await tabTo(page, title);
  await page.keyboard.press("ControlOrMeta+A");
  await page.keyboard.type(corrected);
  await page.keyboard.press("Enter");
  await expect(draft.locator('[data-command-type="update_step"]')).toHaveCount(1);

  await tabTo(page, draft.getByRole("button", { name: "Validate with the API" }));
  await page.keyboard.press("Space");
  await expect(draft.getByRole("status")).toContainText("Valid (not committed)");
  await tabTo(page, draft.getByRole("button", { name: "Commit", exact: true }));
  await page.keyboard.press("Enter");

  await expect(draft).toHaveCount(0);
  await expect(stepButton(page, corrected)).toBeVisible();
  const desired = await pointerRevision(request, project, "desired");
  expect((await revisionBody(request, project, desired!)).body[0].title).toBe(corrected);
});

test("insertion points are keyboard targets and Escape cancels a pending insertion", async ({ page, request }, testInfo) => {
  const project = await createProject(request, testInfo, await readBaseline(request));
  await openBehavior(page, project);
  const gestures = panel(page, "gestures");
  const insert = gestures.getByRole("form", { name: "Insert a step" });
  const anchor = page.getByRole("button", { name: "Insert a step in the behavior body at position 2", exact: true });

  await tabTo(page, page.getByRole("button", { name: "Edit desired" }));
  await page.keyboard.press("Enter");
  await tabTo(page, anchor);
  await page.keyboard.press("Space");
  await expect(insert).toBeVisible();

  // Escape from inside the form cancels the pending insertion without adding a command.
  await tabTo(page, insert.getByLabel("Step kind"));
  await page.keyboard.press("Escape");
  await expect(insert).toHaveCount(0);
  await expect(panel(page, "draft").locator("[data-command-type]")).toHaveCount(0);

  // The same insertion completed by keyboard: choose the point, type a title, press Enter.
  await tabTo(page, anchor, { backwards: true });
  await page.keyboard.press("Enter");
  await tabTo(page, insert.getByLabel("Title", { exact: true }));
  await page.keyboard.type("Record the audit entry");
  await page.keyboard.press("Enter");
  await expect(panel(page, "draft").locator('[data-command-type="insert_step"]')).toHaveCount(1);
});
