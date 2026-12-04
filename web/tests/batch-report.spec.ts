import { test, expect, type Locator, type Page } from "@playwright/test";

const batchId = "b".repeat(32);
// A 32-character key shaped like a model agent key; it names no real vendor or model.
const modelKey = "model:example:benchmark-run-2026";
// Every non-game outcome the harness records, copied from where it is recorded rather than from the
// screen's descriptions, so a code that loses its description fails a test. The first list holds the valid ones.
const validOutcomes = ["AGENT_ABORT", "AGENT_PROTOCOL_FAILURE", "BUDGET_EXHAUSTED"];
const otherOutcomes = ["CAMPAIGN_INTERRUPTED", "INFRASTRUCTURE_FAILURE", "INVALID_EVALUATION", "OPERATOR_ABORT"];

// Serve one batch whose report has the heuristic agent and any others given, then open the dashboard.
async function serveReport(page: Page, others = {}) {
  await page.route("**/api/batches", (route) => route.fulfill({ json: [{
    batch_id: batchId, slots: [{}, {}, {}, {}, {}], config: { deck: "RED", stake: "GOLD" }, split: "development",
  }] }));
  await page.route(`**/api/batches/${batchId}/report`, (route) => route.fulfill({ json: {
    batch_id: batchId, evidence_kinds: ["SYNTHETIC_TEST"],
    agents: { heuristic: {
      planned: 5, valid: 4, wins: 1, game_losses: 1, unresolved: 1,
      non_game_endings: { BUDGET_EXHAUSTED: 1, AGENT_PROTOCOL_FAILURE: 1 },
      non_game_attempts: { BUDGET_EXHAUSTED: 1, AGENT_PROTOCOL_FAILURE: 1, INFRASTRUCTURE_FAILURE: 2 },
      missing_outcome_bounds: [0.2, 0.4], all_attempt_cost_usd: 0,
    }, ...others },
  } }));
  await page.goto("/");
}

async function showReport(page: Page, others = {}) {
  await serveReport(page, others);
  await page.getByRole("button", { name: "Batches & reports", exact: true }).click();
  await page.getByRole("button", { name: "Reveal report", exact: true }).click();
  return page.getByRole("table");
}

// A second agent beside heuristic: the long model key, with a cost whose fourth decimal shows.
const wideAgents = { [modelKey]: {
  planned: 5, valid: 5, wins: 2, game_losses: 1, unresolved: 0,
  non_game_endings: { BUDGET_EXHAUSTED: 1, AGENT_PROTOCOL_FAILURE: 1 },
  non_game_attempts: { BUDGET_EXHAUSTED: 1, AGENT_PROTOCOL_FAILURE: 1, INFRASTRUCTURE_FAILURE: 1 },
  missing_outcome_bounds: [0.4, 0.4], all_attempt_cost_usd: 1.2346,
} };

// Heuristic's row, replacing the default one, and the long model key's, each with codes in both code columns. The model
// key's one per-valid-slot code carries both parentheses, so that column is wider than in the wide report, and at
// 1280 px the table needs more width than its wrapper has.
const populatedAgents = {
  heuristic: {
    planned: 5, valid: 4, wins: 1, game_losses: 1, unresolved: 1,
    non_game_endings: { BUDGET_EXHAUSTED: 1, AGENT_ABORT: 1 },
    non_game_attempts: { OPERATOR_ABORT: 1, BUDGET_EXHAUSTED: 1, INFRASTRUCTURE_FAILURE: 2, AGENT_ABORT: 1 },
    missing_outcome_bounds: [0.2, 0.4], all_attempt_cost_usd: 0,
  },
  [modelKey]: {
    planned: 5, valid: 4, wins: 2, game_losses: 1, unresolved: 1,
    non_game_endings: { AGENT_PROTOCOL_FAILURE: 1 },
    non_game_attempts: { INVALID_EVALUATION: 1, AGENT_PROTOCOL_FAILURE: 1, CAMPAIGN_INTERRUPTED: 1 },
    missing_outcome_bounds: [0.2, 0.4], all_attempt_cost_usd: 1.2346,
  },
};

// Reveal a report with the long model key beside heuristic, by default with the wide report's agents.
// Each element is checked before it is used, so a missing one fails on a matcher rather than at the test timeout.
async function showWideReport(page: Page, agents: object = wideAgents) {
  expect(modelKey).toHaveLength(32);
  await serveReport(page, agents);
  for (const name of ["Batches & reports", "Reveal report"]) {
    const button = page.getByRole("button", { name, exact: true });
    await expect(button).toBeVisible();
    await button.click();
  }
  const table = page.getByRole("table");
  await expect(table).toBeVisible();
  return table;
}

// The key under the report's table, checked first so a missing key fails on a matcher rather than at the test timeout.
async function outcomeKey(page: Page) {
  const key = page.getByLabel("Outcome codes", { exact: true });
  await expect(key).toBeVisible();
  return key;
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

// The top of the line a piece of an element's text renders on, measured with a range over the piece's characters.
function textTop(element: Locator, piece: string) {
  return element.evaluate((node, piece) => {
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const text = walker.currentNode as Text;
      const start = text.data.indexOf(piece);
      if (start < 0) continue;
      const range = document.createRange();
      range.setStart(text, start);
      range.setEnd(text, start + piece.length);
      return Math.round(range.getBoundingClientRect().top);
    }
    throw new Error(`No text node holds "${piece}"`);
  }, piece);
}

// A row's cells in document order: the agent's cell, then its values.
function rowCells(row: Locator) {
  return row.locator("th, td");
}

type Edges = { left: number; right: number };

// Scroll the table's wrapper, wait a frame, and return its widths and visible edges: its box less borders and any scrollbar.
function scrollWrapper(wrapper: Locator, left: number) {
  return wrapper.evaluate(async (node, left) => {
    node.scrollLeft = left;
    await new Promise((resolve) => requestAnimationFrame(resolve));
    const start = node.getBoundingClientRect().left + node.clientLeft;
    return { left: start, right: start + node.clientWidth, scrollWidth: node.scrollWidth, clientWidth: node.clientWidth };
  }, left);
}

// The edges of each line of an element's text, or of its last character only.
function textEdges(element: Locator, { lastCharacter = false } = {}) {
  return element.evaluate((node, lastCharacter) => {
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    const texts: Text[] = [];
    while (walker.nextNode()) texts.push(walker.currentNode as Text);
    const range = document.createRange();
    return (lastCharacter ? texts.slice(-1) : texts).flatMap((text) => {
      range.selectNodeContents(text);
      if (lastCharacter) range.setStart(text, text.length - 1);
      return Array.from(range.getClientRects(), ({ left, right }) => ({ left, right }));
    });
  }, lastCharacter);
}

// Every piece lies between the wrapper's visible edges. The wrapper grows with the table, so only its sides can hide text.
function expectInView(pieces: Edges[], visible: Edges, message: string) {
  expect(pieces.length, message).toBeGreaterThan(0);
  for (const { left, right } of pieces) {
    expect(left, message).toBeGreaterThanOrEqual(visible.left);
    expect(right, message).toBeLessThanOrEqual(visible.right);
  }
}

test("batch report names its columns and groups the non-game counts per valid slot and per attempt", async ({ page }) => {
  const table = await showReport(page);
  // The first header row, then the second, which names the two columns grouped under "Ended outside the game".
  await expect(table.getByRole("columnheader")).toHaveText([
    "Agent", "Wins / valid", "Game losses", "Ended outside the game", "Coverage", "Missing-outcome bounds", "All-attempt cost",
    "Per valid slot", "Per attempt",
  ]);
  const group = table.getByRole("columnheader", { name: "Ended outside the game", exact: true });
  await expect(group).toHaveAttribute("colspan", "2");
  const edges = (header: Locator): Promise<Edges> => header.evaluate((node) => {
    const { left, right } = node.getBoundingClientRect();
    return { left, right };
  });
  const groupEdges = await edges(group);
  for (const name of ["Per valid slot", "Per attempt"]) {
    const { left, right } = await edges(table.getByRole("columnheader", { name, exact: true }));
    expect(left, `${name} starts within the group header`).toBeGreaterThanOrEqual(groupEdges.left);
    expect(right, `${name} ends within the group header`).toBeLessThanOrEqual(groupEdges.right);
  }
  const row = table.getByRole("row").filter({ hasText: "heuristic" });
  await expect(rowCells(row)).toContainText([
    "heuristic", "1 / 4", "1", "2 (BUDGET_EXHAUSTED 1, AGENT_PROTOCOL_FAILURE 1)",
    "4 (BUDGET_EXHAUSTED 1, AGENT_PROTOCOL_FAILURE 1, INFRASTRUCTURE_FAILURE 2)", "4 / 5",
  ]);
});

test("batch report never splits an outcome code from its count", async ({ page }) => {
  const table = await showReport(page);
  const cells = rowCells(table.getByRole("row").filter({ hasText: "heuristic" }));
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
  const cells = rowCells(table.getByRole("row").filter({ hasText: "heuristic" }));
  await expect(cells.nth(1)).toHaveText("1 / 4");
  await expect(cells.nth(5)).toHaveText("4 / 5");
  await expect(cells.nth(6)).toHaveText("20.0% – 40.0%");
  await squeeze(table);
  expect([await lines(cells.nth(1)), await lines(cells.nth(5)), await lines(cells.nth(6))]).toEqual([1, 1, 1]);
});

test("batch report keeps the slash in its Wins / valid header beside Wins when every break happens", async ({ page }) => {
  const table = await showReport(page);
  const header = table.getByRole("columnheader", { name: "Wins / valid", exact: true });
  await expect(header).toHaveText("Wins / valid");
  await squeeze(table);
  expect(await lines(header), "squeezed, the header wraps").toBeGreaterThan(1);
  const wins = await textTop(header, "Wins");
  expect(await textTop(header, "/"), "squeezed, the slash shares a line with Wins").toBe(wins);
});

for (const [width, height] of [[430, 932], [1280, 1000]] as const) {
  test(`batch report keeps the slash in its Wins / valid header beside Wins at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    const table = await showWideReport(page);
    const header = table.getByRole("columnheader", { name: "Wins / valid", exact: true });
    await expect(header).toHaveText("Wins / valid");
    const wins = await textTop(header, "Wins");
    expect(await textTop(header, "/"), `at ${width} px, the slash shares a line with Wins`).toBe(wins);
  });
}

test("batch report explains how slots and attempts are counted", async ({ page }) => {
  await showReport(page);
  const explanation = page.locator("p", { hasText: "in the denominator" });
  await expect(explanation).toContainText("never as game losses");
  await expect(explanation).toContainText("is tried once more, unless the batch stops or its budget runs out");
  await expect(explanation).toContainText("A slot with no valid outcome is unresolved");
  await expect(explanation).toContainText("The per-valid-slot column counts each slot whose valid outcome was not a win or a game loss");
  await expect(explanation).toContainText(
    "The per-attempt column counts every finished attempt that was not a win or a game loss, including valid non-game endings and failures that were retried",
  );
  await expect(explanation).not.toContainText("leave the slot unresolved");
});

for (const [state, agents] of [
  ["with a long agent key", wideAgents],
  ["with a long agent key and a wider code column", populatedAgents],
] as const) {
  test(`batch report shows the whole cost and its header at rest at 1280 px ${state}`, async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 1000 });
    const table = await showWideReport(page, agents);
    const wrapper = table.locator("..");
    const heading = table.getByRole("columnheader", { name: "All-attempt cost", exact: true });
    const cost = rowCells(table.getByRole("row").filter({ hasText: modelKey })).last();
    for (const element of [wrapper, heading, cost]) await expect(element).toBeVisible();
    await expect(cost).toHaveText("$1.2346");
    const visible = await scrollWrapper(wrapper, 0);
    const widths = `scrollWidth ${visible.scrollWidth}, clientWidth ${visible.clientWidth}`;
    expectInView(await textEdges(cost, { lastCharacter: true }), visible, `the cost's last digit is in view at rest (${widths})`);
    expectInView(await textEdges(heading), visible, `the cost header is in view at rest (${widths})`);
  });
}

test("batch report keeps each agent in view beside its values at 430 px", async ({ page }) => {
  await page.setViewportSize({ width: 430, height: 932 });
  const table = await showWideReport(page);
  const agent = table.getByRole("rowheader", { name: modelKey, exact: true });
  await expect(agent).toBeVisible();
  expect(await agent.evaluate((node) => getComputedStyle(node).backgroundColor),
    "the agent's cell is opaque, so values scrolling under it stay hidden").toMatch(/^rgb\(\d+, \d+, \d+\)$/);
  const wrapper = table.locator("..");
  await expect(wrapper).toBeVisible();
  // Two header rows, then one row per agent. The first header row starts with Agent, which spans both header rows;
  // the second holds the subheaders of the two grouped columns.
  await expect(table.getByRole("row")).toHaveCount(4);
  const [headerRow, subheaderRow, ...agentRows] = await table.getByRole("row").all();
  await expect(rowCells(headerRow)).toHaveCount(7);
  for (const row of agentRows) await expect(rowCells(row)).toHaveCount(8);
  const rows = [headerRow, ...agentRows];
  for (const row of rows) await expect(rowCells(row).first()).toBeVisible();
  const subheaders = rowCells(subheaderRow);
  await expect(subheaders).toHaveCount(2);
  expect(await subheaders.evaluateAll((nodes) => nodes.map((node) => getComputedStyle(node).position)),
    "the subheaders scroll with their columns").toEqual(["static", "static"]);
  const { scrollWidth, clientWidth } = await scrollWrapper(wrapper, 0);
  const end = scrollWidth - clientWidth;
  expect(end, "the table scrolls at 430 px").toBeGreaterThan(0);
  const agentHeaderRight = await rowCells(headerRow).first().evaluate((node) => node.getBoundingClientRect().right);
  for (const subheaderLeft of await subheaders.evaluateAll((nodes) => nodes.map((node) => node.getBoundingClientRect().left))) {
    expect(subheaderLeft, "at rest, each subheader sits clear of the Agent header").toBeGreaterThanOrEqual(agentHeaderRight);
  }
  for (const left of [0, end / 2, end]) {
    const visible = await scrollWrapper(wrapper, left);
    for (const [index, row] of rows.entries()) {
      const where = `row ${index} at scrollLeft ${left} of ${end}`;
      expectInView(await textEdges(rowCells(row).first()), visible, `${where}: its agent is in view`);
      const cells: Edges[] = await rowCells(row).evaluateAll((nodes) => nodes.map((node) => {
        const { left, right } = node.getBoundingClientRect();
        return { left, right };
      }));
      const [agentCell, firstValue, lastValue] = [cells[0], cells[1], cells[cells.length - 1]];
      if (left === 0) {
        expect(agentCell.right, `${where}: the agent's cell leaves the first value clear`).toBeLessThanOrEqual(firstValue.left);
      }
      if (left === end) {
        expect(lastValue.left, `${where}: the last value is clear of the agent's cell`).toBeGreaterThanOrEqual(agentCell.right);
        expect(lastValue.left, `${where}: the last value is in view`).toBeGreaterThanOrEqual(visible.left);
        // The scroll range rounds the table's width to whole pixels, so the last value may overhang by under a pixel.
        expect(lastValue.right, `${where}: the last value is in view`).toBeLessThanOrEqual(visible.right + 1);
      }
    }
  }
});

test("batch report names its batch in its heading", async ({ page }) => {
  await showReport(page);
  const heading = page.getByRole("heading", { name: "Synthetic test outcomes" });
  await expect(heading).toContainText(`Batch ${batchId.slice(0, 10)}`);
});

test("batch report lists each code its table shows in a key, once and in alphabetical order", async ({ page }) => {
  await showReport(page);
  const key = await outcomeKey(page);
  await expect(key.locator("dt")).toHaveText(["AGENT_PROTOCOL_FAILURE", "BUDGET_EXHAUSTED", "INFRASTRUCTURE_FAILURE"]);
  await expect(key.locator("dd")).toHaveCount(3);
});

test("batch report describes every non-game outcome the harness records", async ({ page }) => {
  const codes = [...validOutcomes, ...otherOutcomes].sort();
  // Valid outcomes end slots; every outcome appears among the attempts.
  await showReport(page, { [modelKey]: {
    planned: 10, valid: 6, wins: 1, game_losses: 2, unresolved: 4,
    non_game_endings: Object.fromEntries(validOutcomes.map((code) => [code, 1])),
    non_game_attempts: Object.fromEntries(codes.map((code) => [code, 1])),
    missing_outcome_bounds: [0.1, 0.5], all_attempt_cost_usd: 0.5,
  } });
  const key = await outcomeKey(page);
  await expect(key.locator("dt")).toHaveText(codes);
  await expect(key.locator("dd")).toHaveCount(codes.length);
  for (const [index, code] of codes.entries()) {
    const description = key.locator("dd").nth(index);
    await expect(description, `${code} has a description`).toHaveText(/\S/);
    await expect(description, `${code} has a description`).not.toContainText(/no description/i);
  }
});

// A name every object inherits is an unknown code too: a lookup that finds it shows a function or breaks the report.
for (const unknown of ["NOT_A_REAL_CODE", "constructor", "__proto__"]) {
  test(`batch report notes a code it has no description for, never leaving it blank: ${unknown}`, async ({ page }) => {
    // The computed key makes __proto__ an own key, which the served JSON keeps; a plain __proto__ key would set the prototype.
    await showReport(page, { [modelKey]: {
      planned: 5, valid: 4, wins: 2, game_losses: 2, unresolved: 1,
      non_game_endings: {}, non_game_attempts: { [unknown]: 1 },
      missing_outcome_bounds: [0.4, 0.6], all_attempt_cost_usd: 0.25,
    } });
    const key = await outcomeKey(page);
    const codes = ["AGENT_PROTOCOL_FAILURE", "BUDGET_EXHAUSTED", "INFRASTRUCTURE_FAILURE", unknown].sort();
    await expect(key.locator("dt")).toHaveText(codes);
    await expect(key.locator("dd")).toHaveCount(codes.length);
    const note = key.locator("dd").nth(codes.indexOf(unknown));
    await expect(note).toBeVisible();
    await expect(note).toContainText(/no description/i);
  });
}
