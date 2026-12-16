import { expect, type Locator, type Page } from "@playwright/test";

export async function openTechnicalInspection(page: Page) {
  const summary = page.getByText("Exports, display guide and technical inspection", { exact: true });
  const details = summary.locator("..");
  if (!(await details.evaluate((element) => (element as HTMLDetailsElement).open))) await summary.click();
}

async function workerState(page: Page, operatorToken?: string) {
  const token =
    operatorToken ??
    (await (await page.request.get("/api/bootstrap")).json()).operator_token;
  const response = await page.request.get("/api/operator/status", {
    headers: { "X-BH-Operator": token },
  });
  expect(response.ok(), await response.text()).toBe(true);
  const status = await response.json();
  return { running: status.running, active_episode: status.active_episode };
}

export async function awaitIdleWorker(page: Page, operatorToken?: string) {
  await expect.poll(() => workerState(page, operatorToken)).toEqual({ running: false, active_episode: null });
}

// Waits for a launched run to finish, however long it takes within the test's own time.
// The server starts the run's thread before it answers the launch, and reports the worker
// running until that thread returns. The run writes its decisions before the thread
// returns, and clears the active episode on the way out whether it finished or failed; so
// an idle worker after a launch means the run's record is complete. A run that failed is
// complete too, and the review check after this wait fails on it, as it should.
export async function awaitFinishedRun(page: Page, operatorToken?: string) {
  await expect(async () => {
    expect(await workerState(page, operatorToken)).toEqual({ running: false, active_episode: null });
  }).toPass();
}

// Opens a launched run's review once the run has finished.
export async function reviewWhenFinished(page: Page, run: Locator) {
  await awaitFinishedRun(page);
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await run.getByRole("button", { name: "Review", exact: true }).click();
  await expect(page.getByRole("heading", { name: "What was knowable here?" })).toBeVisible();
}
