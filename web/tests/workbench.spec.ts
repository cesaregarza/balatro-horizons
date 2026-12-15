import { test, expect } from "@playwright/test";
import { awaitFinishedRun, awaitIdleWorker, reviewWhenFinished } from "./runHelpers";

test("synthetic run, progressive reveal, escaped annotation, replay-ready branch", async ({
  page,
}) => {
  const failures: string[] = [];
  let verificationPosts = 0;
  page.on("pageerror", (e) => failures.push(e.message));
  page.on("request", (request) => {
    if (
      request.url().endsWith("/api/verify") &&
      request.method() === "POST"
    ) {
      verificationPosts += 1;
    }
  });
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "Runs and experiments" }),
  ).toBeVisible();
  await awaitIdleWorker(page);
  const created = page.waitForResponse(
    (response) =>
      response.url().endsWith("/api/runs") &&
      response.request().method() === "POST",
  );
  await page.getByRole("button", { name: /Start test episode/ }).click();
  const response = await created;
  expect(response.ok(), await response.text()).toBe(true);
  const { episode_id } = await response.json();
  // Launch neither opens the run nor turns on the exposure-recording worker status.
  await expect(page.getByRole("region", { name: "Runs workspace" })).toBeVisible();
  await expect(page.getByText("Worker status hidden", { exact: true })).toBeVisible();
  const newRun = page.locator(".episode-card").filter({ hasText: episode_id.slice(0, 10) });
  await expect(newRun).toBeVisible();
  await reviewWhenFinished(page, newRun);
  await expect(page.getByText("prospective review", { exact: true })).toBeVisible();
  await expect(
    page.getByRole("region", { name: "Research review workspace" }).getByRole("heading", { name: "Recorded decision" }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("region", { name: "Research review workspace" }).getByText("SYNTHETIC TEST", { exact: false }).first(),
  ).toBeVisible();
  await page
    .getByLabel("What tradeoff do you see?")
    .fill('<img src=x onerror="window.hacked=true"> Consider future interest.');
  await page.getByRole("button", { name: "Save assessment" }).click();
  await expect(page.getByText("Saved revision 1")).toBeVisible();
  expect(
    await page.evaluate(() =>
      Object.prototype.hasOwnProperty.call(window, "hacked"),
    ),
  ).toBe(false);
  await page.getByRole("button", { name: "Reveal agent action" }).click();
  await expect(
    page.getByRole("heading", { name: "Recorded decision" }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "After the action" }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: "Reveal consequences" }).click();
  await expect(
    page.getByRole("heading", { name: "After the action" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Next decision", exact: true }).click();
  await expect(page.getByLabel("Revealed decision", { exact: true })).toHaveValue("1");
  await page.getByRole("button", { name: "Previous revealed decision" }).click();
  await expect(page.getByLabel("Revealed decision", { exact: true })).toHaveValue("0");
  await expect(page.getByRole("heading", { name: "After the action" })).toBeVisible();
  await page.getByRole("button", { name: "Return to latest revealed" }).click();
  await expect(page.getByRole("heading", { name: "Recorded decision" })).toHaveCount(0);
  await page.getByRole("button", { name: "Previous revealed decision" }).click();
  await expect(
    page.getByRole("button", { name: "Explore an alternative" }),
  ).toBeEnabled();
  await expect(
    page.getByText(/recorded snapshot is restored/),
  ).toBeVisible();
  await page.getByRole("button", { name: "Explore an alternative" }).click();
  await expect(
    page.getByRole("heading", { name: "Branch from this decision" }),
  ).toBeVisible();
  await page.screenshot({
    path: test.info().outputPath("workbench-review.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "Skip blind", exact: true }).click();
  await expect(page.getByRole("status").filter({ hasText: "Branch created:" })).toBeVisible();
  expect(verificationPosts).toBe(0);
  await page.getByRole("button", { name: "Runs", exact: true }).click();
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await page
    .getByRole("button", { name: "Compare outcomes", exact: true })
    .first()
    .click();
  await expect(
    page.getByRole("heading", {
      name: "Alternative continuation",
      exact: true,
    }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Original run", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Branch", exact: true }),
  ).toBeVisible();
  expect(failures).toEqual([]);
});

test("launch records no exposure for an unrelated stored run", async ({ page }) => {
  const statusPolls: string[] = [];
  await page.goto("/");
  await awaitIdleWorker(page);
  const { operator_token } = await (await page.request.get("/api/bootstrap")).json();
  const unrelated = await page.request.post("/api/runs", {
    headers: { "X-BH-Operator": operator_token },
    data: { agent: "heuristic", offline: true },
  });
  expect(unrelated.ok(), await unrelated.text()).toBe(true);
  const { episode_id: unrelatedId } = await unrelated.json();
  // From here on, only the operator status endpoint could expose the unrelated run.
  page.on("request", (request) => {
    if (request.url().endsWith("/api/operator/status")) statusPolls.push(request.url());
  });
  // The worker accepts Start once the unrelated run has finished. The wait reads the status
  // through the API request context, which never reaches the page's request listener.
  await awaitFinishedRun(page, operator_token);
  const created = page.waitForResponse(
    (response) => response.url().endsWith("/api/runs") && response.request().method() === "POST",
  );
  await page.getByRole("button", { name: /Start test episode/ }).click();
  expect((await created).ok()).toBe(true);
  await expect(page.getByText("Worker status hidden", { exact: true })).toBeVisible();
  const unrelatedRun = page.locator(".episode-card").filter({ hasText: unrelatedId.slice(0, 10) });
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await unrelatedRun.getByRole("button", { name: "Review", exact: true }).click();
  await expect(page.getByRole("heading", { name: "What was knowable here?" })).toBeVisible();
  await expect(page.getByText("prospective review", { exact: true })).toBeVisible();
  expect(statusPolls).toEqual([]);
});

test("mobile control center remains usable", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await expect(
    page.getByRole("button", { name: /Start test episode/ }),
  ).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: test.info().outputPath("workbench-mobile.png"),
    fullPage: true,
  });
});

test("skill access persists for new runs", async ({ page }) => {
  await page.goto("/");
  await awaitIdleWorker(page);
  await page
    .getByRole("button", { name: "Models & budgets", exact: true })
    .click();
  await expect(page.getByLabel("Skill access", { exact: true })).toHaveValue(
    "balatro-guide-v1",
  );
  await page.getByLabel("Skill access", { exact: true }).selectOption("none");
  await page
    .getByRole("button", { name: "Save skill access", exact: true })
    .click();
  await expect(page.getByRole("status")).toContainText(
    "Skill access saved for new runs.",
  );
  await page.reload();
  await page
    .getByRole("button", { name: "Models & budgets", exact: true })
    .click();
  await expect(page.getByLabel("Skill access", { exact: true })).toHaveValue(
    "none",
  );
  await page
    .getByLabel("Skill access", { exact: true })
    .selectOption("balatro-guide-v1");
  await page
    .getByRole("button", { name: "Save skill access", exact: true })
    .click();
  await expect(page.getByRole("status")).toContainText(
    "Skill access saved for new runs.",
  );
});

test("phone review keeps stat words whole and the badge clear of Explore full run", async ({
  page,
}) => {
  await page.setViewportSize({ width: 430, height: 932 });
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "Runs and experiments" }),
  ).toBeVisible();
  await awaitIdleWorker(page);
  const created = page.waitForResponse(
    (response) =>
      response.url().endsWith("/api/runs") &&
      response.request().method() === "POST",
  );
  const start = page.getByRole("button", { name: /Start test episode/ });
  await expect(start).toBeVisible();
  await start.click();
  const response = await created;
  expect(response.ok(), await response.text()).toBe(true);
  const { episode_id } = await response.json();
  const newRun = page.locator(".episode-card").filter({ hasText: episode_id.slice(0, 10) });
  await expect(newRun).toBeVisible();
  await reviewWhenFinished(page, newRun);
  const review = page.getByRole("region", { name: "Research review workspace" });
  const values = review.locator(".stats strong");
  const badge = review.locator(".review-top .badge");
  const explore = review.getByRole("button", { name: "Explore full run", exact: true });
  // At the current stage, each word of each stat-tile value renders on one line,
  // and the header badge stays at least 8 px from the Explore full run button.
  async function expectPhoneLayout(tiles: number) {
    await expect(values).toHaveCount(tiles);
    for (const value of await values.all()) await expect(value).toBeVisible();
    const splitWords = await values.evaluateAll((nodes) =>
      nodes.flatMap((node) => {
        const split: string[] = [];
        const texts = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
        for (let text = texts.nextNode(); text; text = texts.nextNode()) {
          for (const word of text.textContent!.matchAll(/\S+/g)) {
            const range = document.createRange();
            range.setStart(text, word.index!);
            range.setEnd(text, word.index! + word[0].length);
            const rects = range.getClientRects().length;
            if (rects !== 1) split.push(`${word[0]} (${rects} rects) in "${node.textContent}"`);
          }
        }
        return split;
      }),
    );
    expect(splitWords).toEqual([]);
    await expect(badge).toBeVisible();
    await expect(explore).toBeVisible();
    const badgeBox = (await badge.boundingBox())!;
    const buttonBox = (await explore.boundingBox())!;
    // Separation along whichever axis parts the boxes; below zero, they intersect.
    const gap = Math.max(
      buttonBox.y - (badgeBox.y + badgeBox.height),
      badgeBox.y - (buttonBox.y + buttonBox.height),
      buttonBox.x - (badgeBox.x + badgeBox.width),
      badgeBox.x - (buttonBox.x + buttonBox.width),
    );
    expect(gap, "the badge and the button intersect").toBeGreaterThanOrEqual(0);
    expect(gap, "space between the badge and the button").toBeGreaterThanOrEqual(8);
  }
  await expectPhoneLayout(7);
  const revealAction = review.getByRole("button", { name: "Reveal agent action" });
  await expect(revealAction).toBeVisible();
  await revealAction.click();
  await expect(review.getByRole("heading", { name: "Recorded decision" })).toBeVisible();
  await expectPhoneLayout(7);
  const revealConsequences = review.getByRole("button", { name: "Reveal consequences" });
  await expect(revealConsequences).toBeVisible();
  await revealConsequences.click();
  await expect(review.getByRole("heading", { name: "After the action" })).toBeVisible();
  // The observation board, the four "After the action" tiles and the board after the action.
  await expectPhoneLayout(18);
});
