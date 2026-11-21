import { expect, type APIRequestContext, type Locator, type Page, type TestInfo } from "@playwright/test";

/**
 * Fixture setup for the browser tests, done through the real HTTP API exactly as an
 * operator or the CLI would. Every test works in its own project, so tests do not depend
 * on each other or on their order. Only identifiers are read from the reference project
 * that e2e/serve_api.py seeds; nothing ever writes to it.
 */

const REFERENCE_PROJECT = "prj_e2e_reference";
const DEMO_REPOSITORY = { providerKind: "bitbucket_dc", host: "demo.local", repositoryKey: "DEMO/sample" };

export const DEMO_BEHAVIOR_TITLE = "Calculate total";
export const DEMO_STEP_TITLE = "Return original total";

export interface Review {
  runId: string;
  contentSha: string;
}

export interface Baseline {
  /** The reviewed demo pull request every test promotes its behavior from. */
  review: Review;
  itemId: string;
  /** A synthetic review whose only behavior is a fresh-ID rename of the demo behavior. */
  renameReview: Review;
}

export interface TestProject {
  projectId: string;
  name: string;
  attachmentId: string;
  behaviorId: string;
  /** Revision the `current` pointer selects right after promotion. */
  revision: string;
  stepId: string;
  url: string;
}

async function getJson<T>(request: APIRequestContext, path: string): Promise<T> {
  const response = await request.get(path);
  expect(response.status(), `GET ${path}`).toBe(200);
  return (await response.json()) as T;
}

async function postJson<T>(request: APIRequestContext, path: string, data: unknown, status: number): Promise<T> {
  // No surface header: the server attributes these writes to "api", the browser's to "drakon".
  const response = await request.post(path, { data });
  expect(response.status(), `POST ${path}`).toBe(status);
  return (await response.json()) as T;
}

export async function readBaseline(request: APIRequestContext): Promise<Baseline> {
  const behaviors = await getJson<Array<{ projectBehaviorId: string }>>(
    request,
    `/api/projects/${REFERENCE_PROJECT}/behaviors`,
  );
  const history = await getJson<{
    promotions: Array<{ runId: string; comparisonContentSha: string; comparisonItemId: string }>;
  }>(request, `/api/projects/${REFERENCE_PROJECT}/behaviors/${behaviors[0].projectBehaviorId}/history`);
  const promotion = history.promotions[0];
  const reconciliations = await getJson<
    Array<{ reconciliation: { runId: string; comparisonContentSha: string }; candidates: Array<{ kind: string }> }>
  >(request, `/api/projects/${REFERENCE_PROJECT}/reconciliations`);
  const rename = reconciliations.find((view) => view.candidates.some((candidate) => candidate.kind === "rename"));
  expect(rename, "the seeded rename review").toBeTruthy();
  return {
    review: { runId: promotion.runId, contentSha: promotion.comparisonContentSha },
    itemId: promotion.comparisonItemId,
    renameReview: { runId: rename!.reconciliation.runId, contentSha: rename!.reconciliation.comparisonContentSha },
  };
}

/** A new project with the demo repository attached and the demo behavior promoted to `current`. */
export async function createProject(
  request: APIRequestContext,
  testInfo: TestInfo,
  baseline: Baseline,
): Promise<TestProject> {
  const suffix = `${testInfo.testId}_${testInfo.retry}`.replace(/[^A-Za-z0-9]/g, "_");
  const projectId = `prj_${suffix}`;
  const attachmentId = `att_${suffix}`;
  const name = `E2E ${testInfo.title}`.slice(0, 200);
  await postJson(request, "/api/projects", { projectId, name }, 201);
  await postJson(request, `/api/projects/${projectId}/attachments`, { attachmentId, ...DEMO_REPOSITORY }, 201);
  const promotion = await postJson<{ projectBehaviorId: string; behaviorRevision: string }>(
    request,
    `/api/projects/${projectId}/promotions`,
    {
      promotionId: `prm_${suffix}`,
      attachmentId,
      runId: baseline.review.runId,
      comparisonContentSha: baseline.review.contentSha,
      comparisonItemId: baseline.itemId,
      side: "before",
      rationale: "Baseline accepted for a browser test",
    },
    201,
  );
  const revision = await getJson<{ body: { body: Array<{ id: string }> } }>(
    request,
    `/api/projects/${projectId}/behaviors/${promotion.projectBehaviorId}/revisions/${promotion.behaviorRevision}`,
  );
  return {
    projectId,
    name,
    attachmentId,
    behaviorId: promotion.projectBehaviorId,
    revision: promotion.behaviorRevision,
    stepId: revision.body.body[0].id,
    url: `/#/projects/${projectId}/behaviors/${promotion.projectBehaviorId}`,
  };
}

/** Applies a correction outside the browser, as a second person using the API or CLI would. */
export async function applyTransaction(
  request: APIRequestContext,
  project: TestProject,
  transaction: { transactionId: string; baseRevision: string; targetPointer: "current" | "desired"; commands: unknown[] },
): Promise<string> {
  const applied = await postJson<{ outcome: { status: string; resultingRevision: string } }>(
    request,
    `/api/projects/${project.projectId}/behaviors/${project.behaviorId}/transactions`,
    transaction,
    200,
  );
  expect(applied.outcome.status).toBe("applied");
  return applied.outcome.resultingRevision;
}

export async function recordReconciliation(
  request: APIRequestContext,
  project: TestProject,
  review: Review,
): Promise<void> {
  await postJson(
    request,
    `/api/projects/${project.projectId}/reconciliations`,
    { attachmentId: project.attachmentId, runId: review.runId, contentSha: review.contentSha },
    201,
  );
}

export async function requestPublication(
  request: APIRequestContext,
  project: TestProject,
  review: Review,
): Promise<void> {
  await postJson(
    request,
    `/api/projects/${project.projectId}/publications`,
    { attachmentId: project.attachmentId, runId: review.runId, contentSha: review.contentSha },
    200,
  );
}

export interface RevisionBody {
  title: string;
  description: string | null;
  body: Array<{ id: string; type: string; title?: string }>;
}

export async function revisionBody(
  request: APIRequestContext,
  project: TestProject,
  revision: string,
): Promise<RevisionBody> {
  const record = await getJson<{ body: RevisionBody }>(
    request,
    `/api/projects/${project.projectId}/behaviors/${project.behaviorId}/revisions/${revision}`,
  );
  return record.body;
}

export async function pointerRevision(
  request: APIRequestContext,
  project: TestProject,
  kind: "current" | "desired",
): Promise<string | null> {
  const history = await getJson<{ pointers: Array<{ revision: string } | null> }>(
    request,
    `/api/projects/${project.projectId}/behaviors/${project.behaviorId}/history`,
  );
  return history.pointers[kind === "current" ? 0 : 1]?.revision ?? null;
}

/** Opens the behavior page and waits until its diagram is rendered. */
export async function openBehavior(page: Page, project: TestProject): Promise<void> {
  await page.goto(project.url);
  await expect(page.getByRole("heading", { name: DEMO_BEHAVIOR_TITLE, level: 1 })).toBeVisible();
  await expect(page.locator("[data-step-id]").first()).toBeVisible();
}

export const panel = (page: Page, name: "history" | "draft" | "conflict" | "comparison" | "reconciliation" | "publication" | "gestures") =>
  page.locator(`[data-panel="${name}"]`);

/** Step buttons in the diagram, by their accessible name ("Action: <title>"). */
export const stepButton = (page: Page, title: string, kind = "Action") =>
  page.getByRole("button", { name: `${kind}: ${title}`, exact: true });

export const short = (digest: string) => digest.slice(0, 12);

/**
 * Moves keyboard focus to `target` with Tab alone (Shift+Tab when `backwards`), failing if
 * it cannot be reached. This is how a keyboard-only reviewer gets there.
 */
export async function tabTo(page: Page, target: Locator, options: { backwards?: boolean; limit?: number } = {}): Promise<void> {
  const limit = options.limit ?? 80;
  for (let presses = 0; presses < limit; presses += 1) {
    if (await target.evaluate((element) => element === document.activeElement)) return;
    await page.keyboard.press(options.backwards ? "Shift+Tab" : "Tab");
  }
  await expect(target, `reachable with ${limit} Tab presses`).toBeFocused();
}
