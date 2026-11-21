import { expect, test } from "@playwright/test";
import { DEMO_BEHAVIOR_TITLE, createProject, panel, readBaseline, requestPublication } from "./support/program";

test("the project page shows repository access, behaviors, and publication records by state", async ({ page, request }, testInfo) => {
  const baseline = await readBaseline(request);
  const project = await createProject(request, testInfo, baseline);
  await page.goto(`/#/projects/${project.projectId}`);

  // Attaching a repository does not verify access to it; the page says so.
  await expect(page.locator('[data-access="unverified"]')).toHaveText(
    "bitbucket_dc · demo.local · DEMO/sample · access unverified · publication disabled",
  );
  await expect(page.getByRole("link", { name: DEMO_BEHAVIOR_TITLE, exact: true })).toBeVisible();
  await expect(page.getByRole("listitem").filter({ hasText: DEMO_BEHAVIOR_TITLE })).toContainText(
    "current v1 · desired not set",
  );
  const publication = panel(page, "publication");
  await expect(publication).toContainText("Nothing published.");

  // Publication is off on this installation, so a publish request is refused and recorded.
  await requestPublication(request, project, baseline.review);
  await page.reload();

  const records = publication.locator("[data-publication-state]");
  await expect(records).toHaveCount(2);
  for (const kind of ["comparison report", "comparison comment"]) {
    const record = records.filter({ hasText: kind });
    await expect(record).toHaveAttribute("data-publication-state", "refused");
    // A refusal is labelled as one, and a behavior comparison is never shown as success.
    await expect(record).toContainText("PR #1");
    await expect(record).toContainText("Refused (writes_disabled)");
    await expect(record).toContainText("Neutral (informational)");
    await expect(record).not.toContainText("Published");
    await expect(record).not.toContainText("Success");
  }
  await expect(publication).not.toContainText("Nothing published.");
});
