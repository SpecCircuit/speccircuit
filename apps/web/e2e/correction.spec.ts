import { expect, test } from "@playwright/test";
import { forbiddenKeysIn } from "../src/editor/commands";
import {
  DEMO_BEHAVIOR_TITLE,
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
} from "./support/program";

test("a reviewer reaches a behavior from the project list and commits a correction", async ({ page, request }, testInfo) => {
  const project = await createProject(request, testInfo, await readBaseline(request));
  const corrected = "Return the stored total";

  await page.goto("/#/projects");
  await page.getByRole("link", { name: project.name, exact: true }).click();
  await expect(page.getByRole("heading", { name: project.name, level: 1 })).toBeVisible();
  await page.getByRole("link", { name: DEMO_BEHAVIOR_TITLE, exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`#/projects/${project.projectId}/behaviors/${project.behaviorId}$`));
  await expect(stepButton(page, DEMO_STEP_TITLE)).toBeVisible();

  // Outside edit mode nothing in the diagram inserts and there is no draft.
  await expect(page.locator('[data-editing="enabled"]')).toHaveCount(0);
  await expect(panel(page, "draft")).toHaveCount(0);
  await expect(panel(page, "history").locator('[data-pointer="desired"]')).toContainText("not set");

  await page.getByRole("button", { name: "Edit desired" }).click();
  const draft = panel(page, "draft");
  await expect(draft.getByRole("heading")).toHaveText("Draft transaction on desired");
  await expect(draft).toContainText(`Base revision ${short(project.revision)} · 0 commands`);

  await stepButton(page, DEMO_STEP_TITLE).click();
  const edit = panel(page, "gestures").getByRole("group", { name: `Edit step ${project.stepId}` });
  await edit.getByLabel("Title", { exact: true }).fill(corrected);
  await edit.getByRole("button", { name: "Change", exact: true }).click();
  await expect(draft.locator("[data-command-type]")).toHaveCount(1);
  await expect(draft.locator('[data-command-type="update_step"]')).toBeVisible();

  // The browser computes nothing: Commit stays disabled until the API has validated.
  const commit = draft.getByRole("button", { name: "Commit", exact: true });
  await expect(commit).toBeDisabled();
  const validation = page.waitForRequest((sent) => sent.url().endsWith("/transactions:validate"));
  await draft.getByRole("button", { name: "Validate with the API" }).click();
  const sent = await validation;
  const body = sent.postDataJSON() as { baseRevision: string; targetPointer: string; commands: unknown[] };
  expect(body.baseRevision).toBe(project.revision);
  expect(body.targetPointer).toBe("desired");
  expect(body.commands).toHaveLength(1);
  // What actually left the browser carries no layout, viewport, or selection state.
  expect(forbiddenKeysIn(body)).toEqual([]);
  expect(sent.headers()["x-speccircuit-surface"]).toBe("drakon");

  await expect(draft.getByRole("status")).toContainText("Valid (not committed)");
  await expect(draft.getByRole("list", { name: "Semantic changes computed by the API" }).getByRole("listitem")).not.toHaveCount(0);
  // Validation persisted nothing.
  expect(await pointerRevision(request, project, "desired")).toBeNull();

  await commit.click();
  await expect(draft).toHaveCount(0);
  const history = panel(page, "history");
  const applied = history.locator('[data-transaction-status="applied"]');
  await expect(applied).toHaveCount(1);
  await expect(applied).toContainText("Applied");
  await expect(applied).toContainText("on desired · 1 commands from drakon");
  await expect(stepButton(page, corrected)).toBeVisible();

  const desired = await pointerRevision(request, project, "desired");
  expect(desired).not.toBeNull();
  expect(desired).not.toBe(project.revision);
  // Only `desired` moved, and the revision the API stored is the corrected one.
  expect(await pointerRevision(request, project, "current")).toBe(project.revision);
  expect((await revisionBody(request, project, desired!)).body[0].title).toBe(corrected);
  await expect(history.locator('[data-pointer="desired"]')).toContainText(`${short(desired!)} (version 1)`);
  await expect(history.locator('[data-pointer="current"]')).toContainText(`${short(project.revision)} (version 1)`);
  await expect(history.locator("[data-revision]")).toHaveCount(2);

  // The state lives on the server: a reload shows the same thing.
  await page.reload();
  await expect(stepButton(page, corrected)).toBeVisible();
  await expect(panel(page, "comparison").locator("[data-change-type]")).not.toHaveCount(0);
  // The accepted current revision is unchanged and still readable.
  await page.getByRole("button", { name: "Accepted current" }).click();
  await expect(stepButton(page, DEMO_STEP_TITLE)).toBeVisible();
  await expect(stepButton(page, corrected)).toHaveCount(0);
});

test("insert, move, and remove gestures build transactions; a draft can be trimmed or discarded", async ({ page, request }, testInfo) => {
  const project = await createProject(request, testInfo, await readBaseline(request));
  const inserted = "Log the request";
  await openBehavior(page, project);
  await page.getByRole("button", { name: "Edit desired" }).click();
  const draft = panel(page, "draft");
  const gestures = panel(page, "gestures");
  const commands = draft.locator("[data-command-type]");
  const anchor = (position: number) =>
    page.getByRole("button", { name: `Insert a step in the behavior body at position ${position}`, exact: true });

  // Insert an action before the existing step.
  await anchor(1).click();
  const insert = gestures.getByRole("form", { name: "Insert a step" });
  await expect(insert).toContainText("Insert into the behavior body at position 1");
  await insert.getByLabel("Title", { exact: true }).fill(inserted);
  await insert.getByRole("button", { name: "Add to draft" }).click();
  await expect(commands).toHaveCount(1);

  // A second gesture is added and then removed again; a discarded draft is empty.
  await anchor(2).click();
  await insert.getByLabel("Step kind").selectOption("decision");
  await insert.getByLabel("Question", { exact: true }).fill("Is the total cached?");
  await insert.getByLabel("First step on the yes branch").fill("Use the cached total");
  await insert.getByRole("button", { name: "Add to draft" }).click();
  await expect(commands).toHaveCount(2);
  await draft.getByRole("button", { name: "Remove last gesture" }).click();
  await expect(commands).toHaveCount(1);
  await expect(draft.locator('[data-command-type="insert_step"]')).toHaveCount(1);

  await draft.getByRole("button", { name: "Validate with the API" }).click();
  await expect(draft.getByRole("status")).toContainText("Valid (not committed)");
  await draft.getByRole("button", { name: "Commit", exact: true }).click();
  await expect(draft).toHaveCount(0);
  const order = page.locator(".behavior-diagram__sequence [data-step-id] strong");
  await expect(order).toHaveText([inserted, DEMO_STEP_TITLE]);

  // Move the inserted step to the end: choose the step, then the insertion point.
  await page.getByRole("button", { name: "Edit desired" }).click();
  await stepButton(page, inserted).click();
  await gestures.getByRole("button", { name: /^Move…/ }).click();
  await expect(gestures.getByRole("status")).toContainText("choose an insertion point");
  await anchor(3).click();
  await gestures.getByRole("group", { name: "Confirm move" }).getByRole("button", { name: "Move here" }).click();
  await expect(draft.locator('[data-command-type="move_step"]')).toHaveCount(1);
  await draft.getByRole("button", { name: "Validate with the API" }).click();
  await expect(draft.getByRole("status")).toContainText("Valid (not committed)");
  await draft.getByRole("button", { name: "Commit", exact: true }).click();
  await expect(order).toHaveText([DEMO_STEP_TITLE, inserted]);

  // Remove it again, but discard the draft instead of committing: nothing changes.
  const before = await pointerRevision(request, project, "desired");
  await page.getByRole("button", { name: "Edit desired" }).click();
  await stepButton(page, inserted).click();
  await gestures.getByRole("button", { name: "Remove step" }).click();
  await expect(draft.locator('[data-command-type="remove_step"]')).toHaveCount(1);
  await draft.getByRole("button", { name: "Discard draft" }).click();
  await expect(commands).toHaveCount(0);
  await expect(draft.getByRole("button", { name: "Validate with the API" })).toBeDisabled();
  expect(await pointerRevision(request, project, "desired")).toBe(before);
  const stored = await revisionBody(request, project, before!);
  expect(stored.body.map((step) => step.title)).toEqual([DEMO_STEP_TITLE, inserted]);
});

test("undo applies an inverse transaction and keeps every earlier revision", async ({ page, request }, testInfo) => {
  const project = await createProject(request, testInfo, await readBaseline(request));
  const corrected = await applyTransaction(request, project, {
    transactionId: "tx_e2e_to_undo",
    baseRevision: project.revision,
    targetPointer: "desired",
    commands: [
      {
        type: "update_step",
        commandId: "c1",
        stepId: project.stepId,
        patch: { stepType: "action", title: "Return the stored total" },
      },
    ],
  });
  await openBehavior(page, project);
  const history = panel(page, "history");
  await expect(stepButton(page, "Return the stored total")).toBeVisible();
  await expect(history.locator('[data-pointer="desired"]')).toContainText(`${short(corrected)} (version 1)`);
  // The correction came through the API, and the history says so.
  await expect(history.locator('[data-transaction-status="applied"]')).toContainText("from api");

  await history.getByRole("button", { name: "Undo (prepare inverse transaction)" }).click();

  await expect(history.locator('[data-transaction-status="applied"]')).toHaveCount(2);
  await expect(stepButton(page, DEMO_STEP_TITLE)).toBeVisible();
  // Undo is a new transaction that lands on the original revision; nothing was deleted.
  await expect(history.locator('[data-pointer="desired"]')).toContainText(`${short(project.revision)} (version 2)`);
  expect(await pointerRevision(request, project, "desired")).toBe(project.revision);
  await expect(history.locator(`[data-revision="${corrected}"]`)).toBeVisible();
  await expect(history.locator(`[data-revision="${project.revision}"]`)).toBeVisible();
  await expect(history.locator("[data-pointer-move]")).toHaveCount(3);
  expect((await revisionBody(request, project, corrected)).body[0].title).toBe("Return the stored total");
});
