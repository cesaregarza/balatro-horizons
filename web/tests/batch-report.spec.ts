import { test, expect, type Locator, type Page } from "@playwright/test";

const batchId = "b".repeat(32);

async function showReport(page: Page) {
  await page.route("**/api/batches", (route) => route.fulfill({ json: [{
    batch_id: batchId, slots: [{}, {}, {}, {}, {}], config: { deck: "RED", stake: "GOLD" }, split: "development",
  }] }));
  await page.route(`**/api/batches/${batchId}/report`, (route) => route.fulfill({ json: {
    evidence_kinds: ["SYNTHETIC_TEST"],
    agents: { heuristic: {
      planned: 5, valid: 4, wins: 1, game_losses: 1, unresolved: 1,
      non_game_endings: { BUDGET_EXHAUSTED: 1, AGENT_PROTOCOL_FAILURE: 1 },
      non_game_attempts: { BUDGET_EXHAUSTED: 1, AGENT_PROTOCOL_FAILURE: 1, INFRASTRUCTURE_FAILURE: 2 },
      missing_outcome_bounds: [0.2, 0.4], all_attempt_cost_usd: 0,
    } },
  } }));
  await page.goto("/");
  await page.getByRole("button", { name: "Batches & reports", exact: true }).click();
  await page.getByRole("button", { name: "Reveal report", exact: true }).click();
  return page.getByRole("table");
}

// Fix every column at zero width, so text wraps wherever it is allowed to.
async function squeeze(table: Locator) {
  await table.evaluate((node) => {
    node.style.tableLayout = "fixed";
    node.style.width = "0";
  });
}

// The number of lines the element's text renders on.
function lines(element: Locator) {
  return element.evaluate((node) => {
    const range = document.createRange();
    range.selectNodeContents(node);
    return new Set(Array.from(range.getClientRects(), (rect) => Math.round(rect.top))).size;
  });
}

test("batch report separates game losses, valid non-game endings and all-attempt terminals", async ({ page }) => {
  const table = await showReport(page);
  const headers = ["Agent", "Wins / valid", "Game losses", "Non-game endings (valid slots)",
    "Non-game terminals (all attempts)", "Coverage"];
  await expect(table.getByRole("columnheader")).toContainText(headers);
  const row = table.getByRole("row").filter({ hasText: "heuristic" });
  await expect(row.getByRole("cell")).toContainText([
    "heuristic", "1 / 4", "1", "2 (BUDGET_EXHAUSTED 1, AGENT_PROTOCOL_FAILURE 1)",
    "4 (BUDGET_EXHAUSTED 1, AGENT_PROTOCOL_FAILURE 1, INFRASTRUCTURE_FAILURE 2)", "4 / 5",
  ]);
});

test("batch report never splits an outcome code from its count", async ({ page }) => {
  const table = await showReport(page);
  const cells = table.getByRole("row").filter({ hasText: "heuristic" }).getByRole("cell");
  await squeeze(table);
  for (const [column, pairs] of [
    [3, ["BUDGET_EXHAUSTED 1", "AGENT_PROTOCOL_FAILURE 1"]],
    [4, ["BUDGET_EXHAUSTED 1", "AGENT_PROTOCOL_FAILURE 1", "INFRASTRUCTURE_FAILURE 2"]],
  ] as const) {
    // Each code and its count form one element that stays on one line while the squeezed cell wraps.
    const units = cells.nth(column).locator("*", { hasText: /^[A-Z][A-Z0-9_]* \d+$/ });
    await expect(units).toHaveText([...pairs]);
    for (const unit of await units.all()) expect(await lines(unit)).toBe(1);
    expect(await lines(cells.nth(column))).toBeGreaterThanOrEqual(pairs.length);
  }
});

test("batch report keeps every ratio and the missing-outcome bounds on one line", async ({ page }) => {
  const table = await showReport(page);
  const cells = table.getByRole("row").filter({ hasText: "heuristic" }).getByRole("cell");
  await expect(cells.nth(1)).toHaveText("1 / 4");
  await expect(cells.nth(5)).toHaveText("4 / 5");
  await expect(cells.nth(6)).toHaveText("20.0% – 40.0%");
  await squeeze(table);
  expect([await lines(cells.nth(1)), await lines(cells.nth(5)), await lines(cells.nth(6))]).toEqual([1, 1, 1]);
});

test("batch report explains how slots and attempts are counted", async ({ page }) => {
  await showReport(page);
  const explanation = page.locator("p", { hasText: "in the denominator" });
  await expect(explanation).toContainText("never as game losses");
  await expect(explanation).toContainText("is tried once more, unless the batch stops or its budget runs out");
  await expect(explanation).toContainText("A slot with no valid outcome is unresolved");
  await expect(explanation).toContainText(
    "every finished attempt that was not a win or a game loss, including valid non-game endings and failures that were retried",
  );
  await expect(explanation).not.toContainText("leave the slot unresolved");
});
