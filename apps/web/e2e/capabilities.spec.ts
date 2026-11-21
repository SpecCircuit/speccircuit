import { expect, test, type Page } from "@playwright/test";
import { DEMO_STEP_TITLE, applyTransaction, createProject, openBehavior, panel, readBaseline, stepButton } from "./support/program";

/**
 * The server decides whether the graphical editor and program writes are available
 * (`GET /api/program`). These tests change only that one answer on its way to the browser;
 * every other request reaches the real API. That the API itself keeps working with the
 * editor disabled is proven headlessly by tests/test_api_program.py.
 */
async function reportCapabilities(page: Page, overrides: Record<string, boolean>): Promise<void> {
  await page.route("**/api/program", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), ...overrides } });
  });
}

test("with the graphical editor disabled the page is read-only and points to the API and CLI", async ({ page, request }, testInfo) => {
  const project = await createProject(request, testInfo, await readBaseline(request));
  await reportCapabilities(page, { graphicalEditorEnabled: false });
  await openBehavior(page, project);

  await expect(page.getByRole("note").filter({ hasText: "The graphical editor is disabled on this installation." })).toContainText(
    "Every correction remains available through the API and `speccircuit-program`.",
  );
  await expect(page.getByRole("button", { name: /^Edit / })).toHaveCount(0);
  await expect(page.locator('[data-editing="enabled"]')).toHaveCount(0);
  // History and the behavior itself stay readable.
  await expect(stepButton(page, DEMO_STEP_TITLE)).toBeVisible();
  await expect(panel(page, "history").locator("[data-revision]")).toHaveCount(1);
});

test("with program writes disabled no edit or undo control is offered", async ({ page, request }, testInfo) => {
  const project = await createProject(request, testInfo, await readBaseline(request));
  await applyTransaction(request, project, {
    transactionId: "tx_e2e_before_rollback",
    baseRevision: project.revision,
    targetPointer: "desired",
    commands: [{ type: "update_behavior", commandId: "c1", patch: { description: "Corrected before writes were switched off." } }],
  });
  await reportCapabilities(page, { writesEnabled: false });
  await openBehavior(page, project);

  await expect(page.getByRole("button", { name: "Edit desired" })).toBeDisabled();
  const history = panel(page, "history");
  await expect(history.locator('[data-transaction-status="applied"]')).toHaveCount(1);
  await expect(history.getByRole("button", { name: /^Undo/ })).toHaveCount(0);
});
