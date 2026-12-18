import { expect, test, type Page } from "@playwright/test";

const PLAN = "a".repeat(32);
// Planted where a leaking server would put them: the page must render only the fields it names.
const SENTINELS = ["ZZSEEDSENTINEL", "run-sentinel-0001", "worker-sentinel", "evidence-sentinel-text"];
const live = { available: true, run_state: "running", worker: { stage: "play", state: "running", actions: 41, beats: 9, started_at: "2030-01-01T11:50:00Z", worker_id: SENTINELS[2] }, model_spend_usd: 0.42, model_exposure_usd: 0.01, model_cap_usd: 1, infrastructure_usd: 0.12, run_id: SENTINELS[1] };
const attempt = (fields: object) => ({ attempt: 1, category: "win", ante: 8, rounds: 24, cost_usd: 0.5, cost_status: "measured", closed: true, surplus: false, live, reason: SENTINELS[3], ...fields });
const slot = (label: string, state: string, attempts: object[], fields: object = {}) => ({ label, deck: "RED", role: "primary", condition: "guide", replicate: 1, state, outcome: state, attempts, ...fields });
// One priced ordinary attempt ($0.40), one priced surplus attempt ($0.85) and one unmeasured one.
const spend = {
  attempts: 3, priced: 2, total_usd: 1.25, mean_usd: 0.625, median_usd: 0.625, min_usd: 0.4, max_usd: 0.85, stdev_usd: 0.225,
  model_usd: 0.95, infrastructure_usd: 0.3, actions: 80, model_usd_per_action: 0.011875,
};
const condition = {
  name: "guide", planned: 4, attempts: 2, covered: 1, wins: 1, spend,
  slots: { covered: 1, uncovered: 1, stopped: 0, incomplete: 0, unresolved: 0, open: 2 },
  win_count_range: { low: 1, high: 4, planned: 4 }, covered_games_win_rate: 1,
  cost_per_valid_game_usd: { mean: 0.5, median: 0.5, max: 0.5, games: 1 }, measured_attempt_cost_usd: 1.25,
  surplus_attempts: 1, categories: { win: 2, game_loss: 0 }, ante_reached: { "8": 1 }, rounds_reached: { "24": 1 },
  max_episode_cost_usd: 1, max_batch_cost_usd: 2, seed: SENTINELS[0],
};
const study = {
  plan_id: PLAN, computed_at: "2030-01-01T12:00:00Z", every_seconds: 300, age_seconds: 60, stale: false,
  live_read_at: "2030-01-01T12:01:00Z", study_policy: "no-soul-v1", unassignable_attempts: 1,
  models: [{ model: "model-a", reasoning_effort: "high", conditions: ["guide", "rules-only"], spend }],
  conditions: [condition],
  slots: [
    slot("S01", "covered", [attempt({}), attempt({ attempt: 2, closed: false, surplus: true, live: { ...live, available: false, run_state: null, worker: null } })], { seed: SENTINELS[0] }),
    slot("S02", "uncovered", [attempt({ category: "win" })]),
    slot("S03", "open", []),
    slot("S04", "open", []),
  ],
  crosswalk: { links: [{ run_id: SENTINELS[1] }] },
};

type Answer = { status?: number; body: unknown; delay?: number };
const listed = (plan_id: string) => ({ plan_id, computed_at: study.computed_at, age_seconds: 60, stale: false });

async function mockStudy(page: Page, answer: (plan: string) => Answer, listing: () => object[] = () => [listed(PLAN)]) {
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/bootstrap") return route.fulfill({ json: { operator_token: "mock", config: { workbench: false, models: {}, model_capabilities: {}, budgets: {} }, workbench: false, view_only: true, paid_credentials: {} } });
    if (path === "/api/study") return route.fulfill({ json: listing() });
    if (path.startsWith("/api/study/")) {
      const { status = 200, body, delay = 0 } = answer(path.slice("/api/study/".length));
      await new Promise((done) => setTimeout(done, delay));
      return route.fulfill({ status, json: body }).catch(() => undefined);
    }
    if (["/api/episodes", "/api/panels", "/api/batches", "/api/cloud/scores"].includes(path)) return route.fulfill({ json: [] });
    if (path === "/api/operator/status") return route.fulfill({ json: { running: false, active_episode: null, episodes: [], error: null } });
    return route.fulfill({ json: {} });
  });
}

test("phone study tab shows the headline, the slot grid and each attempt, and nothing else", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockStudy(page, () => ({ body: study }));
  await page.goto("/");
  await page.getByRole("navigation").getByRole("button", { name: "Study & scores", exact: true }).click();
  await expect(page).toHaveURL(/#study$/);
  await expect(page.getByRole("heading", { name: "Study & scores", level: 1 })).toBeVisible();
  await expect(page.getByText(/base count/)).toBeVisible();
  const arm = page.getByRole("region", { name: "Condition guide" });
  await expect(arm).toContainText("1 of 4");
  await expect(arm).toContainText("1–4 of 4");
  await expect(arm).toContainText("$1.00 a game · $2.00 a batch");
  await expect(page.getByRole("region", { name: "Times" })).toContainText(/01 Jan 2030, 12:00:00 UTC, every 300 seconds/);
  await expect(page.getByRole("region", { name: "Times" })).toContainText(/12:01:00 UTC/);
  await expect(page.getByText("1 attempt can't be placed in any slot.")).toBeVisible();
  const slots = page.getByRole("list", { name: "Slots for guide" }).getByRole("listitem");
  await expect(slots).toHaveCount(4);
  await slots.first().locator("summary").click();
  await expect(slots.first()).toContainText("closed the slot");
  await expect(slots.first()).toContainText("play (running), 41 actions");
  await expect(slots.first()).toContainText("$0.42 of $1.00");
  await expect(slots.first()).toContainText("surplus");
  await expect(slots.first()).toContainText("Live status unavailable.");
  await expect(arm.getByRole("figure").filter({ hasText: "Ante reached" })).toBeVisible();
  const text = await page.locator("body").innerText();
  for (const sentinel of SENTINELS) expect(text).not.toContain(sentinel);
  expect(await page.locator("html").innerHTML()).not.toContain(SENTINELS[0]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("each condition sits under its model and level, with the report's spend charted and the measured spend labeled for what it sums", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }));
  await page.goto("/#study");
  const group = page.getByRole("region", { name: "Model model-a · high reasoning" });
  await expect(group.getByRole("heading", { name: "model-a · high reasoning", level: 2 })).toBeVisible();
  const arm = group.getByRole("region", { name: "Condition guide" });
  await expect(arm).toContainText("Measured attempt spend (includes surplus; excludes unmeasured)$1.25 · 2 of 3 attempts priced");
  await expect(arm).not.toContainText("over 2 attempts");
  const perGame = arm.getByRole("figure").filter({ hasText: "Spend per priced attempt, 2 of 3 attempts priced" });
  for (const row of ["Min$0.40", "Median$0.625", "Mean$0.625", "Max$0.85", "Spread (standard deviation) $0.225"]) await expect(perGame).toContainText(row);
  const split = arm.getByRole("figure").filter({ hasText: "Model and infrastructure spend" });
  for (const row of ["Model$0.95", "Infrastructure$0.30", "Model spend per committed action $0.011875, over 80 actions"]) await expect(split).toContainText(row);
  await expect(group.getByRole("region", { name: "Spend for model-a · high reasoning" })).toContainText("Max$0.85");
});

test("a stale view says so", async ({ page }) => {
  await mockStudy(page, () => ({ body: { ...study, age_seconds: 900, stale: true } }));
  await page.goto("/#study");
  await expect(page.getByText(/Stale: the view is 15 minutes old/)).toBeVisible();
});

for (const code of ["STUDY_VIEW_MALFORMED", "CLOUD_LEDGER_UNREADABLE"]) {
  test(`${code} replaces the page with its code, never old data`, async ({ page }) => {
    let reads = 0;
    await mockStudy(page, () => (++reads === 1 ? { body: study } : { status: 503, body: { error: code } }));
    await page.goto("/#study");
    await expect(page.getByRole("region", { name: "Condition guide" })).toBeVisible();
    await expect(page.getByRole("alert")).toContainText(code, { timeout: 15000 });
    await expect(page.getByRole("region", { name: "Condition guide" })).toHaveCount(0);
  });
}

test("a plan on screen that the listing marks damaged shows its code, not the old study", async ({ page }) => {
  let lists = 0;
  await mockStudy(page, () => ({ body: study }), () => (++lists === 1 ? [listed(PLAN)] : [{ plan_id: PLAN, error: "STUDY_VIEW_MALFORMED" }]));
  await page.goto("/#study");
  await expect(page.getByRole("region", { name: "Condition guide" })).toBeVisible();
  await expect(page.getByRole("alert")).toContainText("STUDY_VIEW_MALFORMED", { timeout: 15000 });
  await expect(page.getByRole("region", { name: "Condition guide" })).toHaveCount(0);
});

const OTHER = "b".repeat(32);
const other = { ...study, plan_id: OTHER, conditions: [{ ...condition, name: "rules-only" }], slots: [] };
for (const late of [{ body: study }, { status: 503, body: { error: "STUDY_VIEW_MALFORMED" } }]) {
  test(`a late ${late.status ? "failure" : "answer"} for the last plan never shows under the next`, async ({ page }) => {
    await mockStudy(page, (plan) => (plan === OTHER ? { body: other } : { ...late, delay: 3000 }), () => [listed(PLAN), listed(OTHER)]);
    await page.goto("/#study");
    await page.getByLabel("Plan").selectOption(OTHER);
    // Promptly, not after the ten-second interval.
    await expect(page.getByRole("region", { name: "Condition rules-only" })).toBeVisible({ timeout: 2000 });
    await page.waitForTimeout(3500);
    await expect(page.getByRole("region", { name: "Condition rules-only" })).toBeVisible();
    await expect(page.getByRole("region", { name: "Condition guide" })).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
  });
}

test("the first published study is visible without a queue and a zero win rate still plots", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const report = { ...study, conditions: [{ ...condition, wins: 0, covered_games_win_rate: 0 }] };
  await mockStudy(page, () => ({ body: report }));
  await page.goto("/#study");
  const scores = page.getByRole("region", { name: "Benchmark scores" });
  await expect(scores).toContainText("Published study");
  await expect(scores).toContainText("model-a · high · guide");
  await expect(scores).toContainText("1 / 4");
  await expect(scores).toContainText("0%");
  await expect(scores).toContainText("$0.50 per game · 0% wins");
  await expect(scores).toContainText("model + worker cost");
  await expect(scores.locator(".pareto-pin")).toHaveCount(1);
  await expect(scores.locator(".pareto-pin")).toBeInViewport({ ratio: 1 });
  await expect(scores.locator(".pareto-plot svg")).toHaveCount(0);
  await expect(scores).not.toContainText("Dominated");
  await expect(scores.getByRole("link", { name: /Cloud Workers/ })).toHaveAttribute("href", "#cloud");
});

test("empty scores keep the chart visible with a route to Cloud Workers", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }), () => []);
  await page.goto("/#study");
  const scores = page.getByRole("region", { name: "Benchmark scores" });
  await expect(scores.getByRole("figure", { name: "Pareto front" })).toContainText("No scored games yet");
  await expect(scores.locator(".pareto-pin")).toHaveCount(0);
  await expect(scores.getByRole("link")).toHaveAttribute("href", "#cloud");
});

for (const shared of [true, false]) {
  test(`study conditions require identical covered games to draw a front (shared = ${shared})`, async ({ page }) => {
    const second = { ...condition, name: "rules-only", wins: 0, covered_games_win_rate: 0,
      cost_per_valid_game_usd: { ...condition.cost_per_valid_game_usd, mean: 0.75 } };
    const slots = [...study.slots, slot(shared ? "S01" : "S02", "covered", [], { condition: second.name })];
    await mockStudy(page, () => ({ body: { ...study, slots, conditions: [condition, second] } }));
    await page.goto("/#study");
    const graph = page.getByRole("figure", { name: "Pareto front" });
    await expect(graph.locator(".pareto-pin")).toHaveCount(2);
    // A lone efficient option gets a ring. There's no second frontier point to connect.
    await expect(graph.locator(".pareto-pin[data-front=true]")).toHaveCount(shared ? 1 : 0);
    await expect(graph.locator("svg")).toHaveCount(0);
    await expect(graph.locator(".pareto-pin[data-front=false]")).toHaveCount(shared ? 1 : 0);
    if (!shared) await expect(graph).toContainText("different games");
  });
}

for (const width of [390, 1280]) {
  test(`benchmark scores compare shared seeds without a published study at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await mockStudy(page, () => ({ body: study }), () => []);
    const row = {
      agent: "player", preset: "guide", model: "example", effort: "low",
      planned: 5, valid: 3, wins: 2, game_losses: 1, other_endings: 0, synthetic: 1,
      paired_model_usd_per_game_range: { low: 0.25, high: 0.25 }, paired_win_rate: 0.5, on_frontier: true,
      win_rate: 2 / 3, paired_wins: 1, mean_ante: 6.5, mean_rounds: 17, mean_actions: 42,
      model_usd: 1.25, model_pending: false, retries: 1, seed: SENTINELS[0],
    };
    const latest = { created_at: study.computed_at, queue: "paired", stake: "GOLD", state: "complete", paired: 2,
      infrastructure_usd: 0.09, rows: [row, { ...row, effort: "high", paired_wins: 2,
        paired_win_rate: 1, paired_model_usd_per_game_range: { low: 0.5, high: 0.5 } }] };
    const earlier = { ...latest, stake: "WHITE", created_at: "2030-01-01T11:00:00Z", state: "stopped",
      rows: [{ ...row, valid: 0, wins: 0, game_losses: 0, win_rate: null, paired_wins: 0,
        paired_model_usd_per_game_range: null, paired_win_rate: null, on_frontier: null }] };
    await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [latest, earlier] }));
    await page.goto("/#study");
    const scores = page.getByRole("region", { name: "Benchmark scores" });
    await expect(scores).toContainText("Worker cost $0.09");
    await expect(scores.getByLabel("Benchmark launch").locator("option:checked")).toContainText("Gold Stake");
    const low = scores.getByRole("article").filter({ hasText: "example · low" });
    const graph = scores.getByRole("figure", { name: "Pareto front" });
    await expect(graph).toBeVisible();
    await expect(graph.locator(".pareto-pin")).toHaveCount(2);
    const agent = graph.locator(".pareto-agents button").first();
    await expect(agent).toContainText("$0.25 per game · 50% wins");
    await agent.click();
    await expect(graph.locator(".pareto-pin").first()).toHaveAttribute("aria-pressed", "true");
    const pins = await graph.locator(".pareto-pin").evaluateAll((nodes) => nodes.map((node) => getComputedStyle(node).backgroundColor));
    expect(pins[0]).toBe(pins[1]);
    const fills = await graph.locator(".pareto-pin").evaluateAll((nodes) => nodes.map((n) => getComputedStyle(n).backgroundImage));
    expect(fills[0]).toContain("20%");
    expect(fills[1]).toContain("60%");
    await expect(agent.locator(".pareto-number")).toHaveCSS("background-image", fills[0]);
    await expect(agent.locator(".pareto-number")).toHaveCSS("background-color", pins[0]);
    await expect(low.locator(".score-rate strong")).toHaveCSS("color", pins[0]);
    await expect(low.locator(".score-track span")).toHaveCSS("background-color", pins[0]);
    await expect(low).toContainText("66.7% win rate");
    await expect(low).toContainText("Wins on shared seeds1 / 2");
    await expect(low).toContainText("Mean ante6.5");
    await expect(low).toContainText("$1.25");
    await expect(low).toContainText("Synthetic games excluded · 1");
    await expect(scores).toContainText("Each position counts once");
    await expect(low).not.toContainText("Retries");
    await expect(scores.getByRole("article").last()).toContainText("Wins on shared seeds2 / 2");
    expect(await page.locator("html").innerHTML()).not.toContain(SENTINELS[0]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await scores.getByLabel("Benchmark launch").selectOption(earlier.created_at);
    await expect(scores.getByLabel("Benchmark launch").locator("option:checked")).toContainText("White Stake");
    await expect(scores).toContainText("— win rate");
    await expect(scores).not.toContainText("Wins on shared seeds");
    await expect(graph).toContainText("The first point appears");
    await expect(graph.locator(".pareto-pin")).toHaveCount(0);
    await page.getByRole("button", { name: "Batches & reports", exact: true }).click();
    await expect(page).toHaveURL(/#batches$/);
    await expect(scores).toContainText("66.7% win rate");
    await expect(scores.getByRole("article")).toHaveCount(2);
    await expect(graph).toBeVisible();
  });
}

test("a cost range whose ends round to the same cents keeps both ends visible", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockStudy(page, () => ({ body: study }));
  const row = {
    agent: "player", preset: "guide", model: "example", effort: "low", planned: 2, valid: 2,
    wins: 1, game_losses: 1, other_endings: 0, synthetic: 0, win_rate: 0.5, paired_wins: 1,
    mean_ante: 5, mean_rounds: 12, mean_actions: 87, model_usd: 0.15, model_pending: false,
    paired_model_usd_per_game_range: { low: 0.075, high: 0.075 }, paired_win_rate: 0.5, on_frontier: true,
  };
  const launch = { created_at: study.computed_at, queue: "paired", state: "stopped", paired: 2,
    infrastructure_usd: 0.09, rows: [row,
      { ...row, effort: "high", paired_model_usd_per_game_range: { low: 0.076842675, high: 0.077283525 },
        held_usd: 0.0009, paired_win_rate: 0.4, on_frontier: false }] };
  await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [launch] }));
  await page.goto("/#study");
  const graph = page.getByRole("figure", { name: "Pareto front" });
  const buttons = graph.locator(".pareto-agents button");
  await expect(buttons.filter({ hasText: "example · high" })).toContainText("$0.0768–$0.0773 per game");
  // Equal ends still show one number.
  await expect(buttons.filter({ hasText: "example · low" })).toContainText("$0.08 per game");
  await expect(buttons.filter({ hasText: "example · low" })).not.toContainText("–");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("a cost range whose ends still agree at six places shows the held increment", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockStudy(page, () => ({ body: study }));
  const row = {
    agent: "player", preset: "guide", model: "example", effort: "low", planned: 2, valid: 2,
    wins: 1, game_losses: 1, other_endings: 0, synthetic: 0, win_rate: 0.5, paired_wins: 1,
    mean_ante: 5, mean_rounds: 12, mean_actions: 87, model_usd: 0, model_pending: false,
    paired_model_usd_per_game_range: { low: 0, high: 0.0000004 }, held_usd: 0.0000008,
    paired_win_rate: 0.5, on_frontier: true,
  };
  const launch = { created_at: study.computed_at, queue: "paired", state: "stopped", paired: 2,
    infrastructure_usd: 0.09, rows: [row,
      { ...row, effort: "high", paired_model_usd_per_game_range: { low: 0.08, high: 0.0800004 },
        model_usd: 0.16, paired_win_rate: 0.4, on_frontier: false }] };
  await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [launch] }));
  await page.goto("/#study");
  const graph = page.getByRole("figure", { name: "Pareto front" });
  const buttons = graph.locator(".pareto-agents button");
  const free = buttons.filter({ hasText: "example · low" });
  await expect(free).toContainText("$0.00 + $0.0000004 held per game");
  await expect(free).toContainText("High end includes held charges");
  const dear = buttons.filter({ hasText: "example · high" });
  await expect(dear).toContainText("$0.08 + $0.0000004 held per game");
  await expect(dear).toContainText("High end includes held charges");
  await expect(graph).not.toContainText("e-7");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("Pareto front groups tied points and distinguishes pending and dominated agents", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }));
  const row = {
    agent: "player", preset: "guide", model: "example", effort: "low", planned: 2, valid: 2,
    wins: 1, game_losses: 1, other_endings: 0, synthetic: 0, win_rate: 0.5, paired_wins: 1,
    mean_ante: 5, mean_rounds: 12, mean_actions: 87, model_usd: 0, model_pending: false,
    paired_model_usd_per_game_range: { low: 0, high: 0 }, paired_win_rate: 0.5, on_frontier: true,
  };
  const launch = { created_at: study.computed_at, queue: "paired", state: "stopped", paired: 2,
    infrastructure_usd: 0.09, rows: [row, { ...row, effort: "medium" },
      { ...row, effort: "high", paired_model_usd_per_game_range: { low: 0.5, high: 0.75 }, model_usd: 1.5,
        held_usd: 0.5, on_frontier: false },
      { ...row, effort: "max", model_pending: true, paired_model_usd_per_game_range: null, on_frontier: null }] };
  const free = { ...launch, created_at: "2030-01-01T11:00:00Z", rows: launch.rows.slice(0, 2) };
  await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [launch, free] }));
  await page.goto("/#study");
  const graph = page.getByRole("figure", { name: "Pareto front" });
  await expect(graph.locator(".pareto-pin")).toHaveCount(2);
  await expect(graph.locator(".pareto-pin[data-front=true]")).toHaveCount(1);
  await expect(graph.locator(".pareto-pin[data-front=true]")).toHaveCSS("background-image", /conic-gradient/);
  await expect(graph.locator(".pareto-number").first()).toHaveCSS("background-image", /conic-gradient/);
  await expect(graph).toContainText("example · low");
  await expect(graph).toContainText("example · medium");
  await expect(graph).not.toContainText("example · max");
  await expect(graph).toContainText("unsettled costs");
  await graph.locator(".pareto-pin[data-front=false]").press("Enter");
  const dear = graph.locator(".pareto-agents button[aria-pressed=true]");
  await expect(dear).toContainText("example · high");
  // A held charge shows both ends; the chart places the agent at the high end.
  await expect(dear).toContainText("$0.50–$0.75 per game · 50% wins");
  await expect(dear).toContainText("High end includes held charges");
  await expect(graph.locator(".pareto-pin[data-front=false]")).toHaveAttribute("style", /left: 93.75%/);
  await expect(graph.locator(".pareto-agents button").first()).toContainText("$0.00 per game · 50% wins");
  await expect(graph.locator(".pareto-agents button").first()).not.toContainText("held charges");
  await page.getByLabel("Benchmark launch").selectOption(free.created_at);
  await expect(graph).toContainText("zero model cost");
  await expect(graph.locator(".pareto-pin")).toHaveCount(1);
  await expect(graph.locator(".pareto-x")).toHaveText("$0.00");
  await expect(graph.locator("svg")).toHaveCount(0);
  await page.getByLabel("Benchmark launch").selectOption("report");
  await expect(graph).toContainText("model + worker cost");
  await expect(graph.locator(".pareto-pin")).toHaveCount(1);
  await expect(graph).not.toContainText("zero model cost");
});

for (const width of [390, 1280]) {
  test(`benchmark scores list each position's games under the cards at ${width}px`, async ({ page }) => {
    await page.clock.install();
    await page.setViewportSize({ width, height: 844 });
    await mockStudy(page, () => ({ body: study }), () => []);
    const row = {
      agent: "player", preset: "guide", model: "example", effort: "low", planned: 3, valid: 2,
      wins: 1, game_losses: 1, other_endings: 0, synthetic: 0, win_rate: 0.5, paired_wins: 1,
      mean_ante: 5, mean_rounds: 12, mean_actions: 87, model_usd: 0.3, model_pending: false,
      paired_model_usd_per_game_range: { low: 0.1, high: 0.1 }, paired_win_rate: 0.5, on_frontier: true,
    };
    const blank = { state: "ended", result: null, ending: null, ante: null, rounds: null, actions: null,
      model_usd: null, held_usd: null, replayed: null };
    const win = { ...blank, result: "win", ante: 8, rounds: 24, actions: 300, model_usd: 0.2, held_usd: 0 };
    const loss = { ...blank, result: "game_loss", ante: 4, rounds: 11, actions: 90, model_usd: 0.1, held_usd: 0.02 };
    const failed = { ...blank, result: "not_scored", ending: "worker_failed:episode", model_usd: 0.03, held_usd: 0 };
    const replayed = { ...win, model_usd: 0.3, play_seconds: 4840,
      replayed: { ending: "worker_failed:episode", model_usd: 0.04, held_usd: 0.01 } };
    const two = { created_at: study.computed_at, queue: "paired", stake: "GOLD", state: "running", paired: 1,
      finished: 4, playing: 1, awaiting_import: 0, infrastructure_usd: null,
      rows: [row, { ...row, effort: "high", timed_games: 2, median_play_seconds: 3035, longest_play_seconds: 4840 }],
      positions: [
        { position: 1, games: [win, { ...loss, play_seconds: 1230 }] },
        { position: 2, games: [failed, replayed] },
        { position: 3, games: [{ ...blank, state: "playing", model_usd: 0.01, held_usd: 0 },
          { ...blank, state: "queued" }] }] };
    const one = { ...two, created_at: "2030-01-01T11:00:00Z", state: "complete", paired: 2,
      rows: [row], positions: [{ position: 1, games: [win] }, { position: 2, games: [loss] },
        { position: 3, games: [{ ...blank, state: "not_run", result: "not_scored" }] }] };
    const pending = { ...two, awaiting_import: 1, rows: [{ ...row, valid: 1, wins: 0, win_rate: 0 }, two.rows[1]],
      positions: [{ position: 1, games: [{ ...blank, state: "awaiting_import" }, loss] }, ...two.positions.slice(1)] };
    let verified = false;
    await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [verified ? two : pending, one] }));
    await page.goto("/#study");
    const scores = page.getByRole("region", { name: "Benchmark scores" });
    const table = scores.getByRole("table", { name: "Games by position" });
    await expect(scores).toContainText("3 / 6 scored · 1 playing · 1 verifying");
    await expect(table).toContainText("Verifying…");
    verified = true;
    await page.clock.fastForward(10100);
    await expect(scores).toContainText("4 / 6 scored · 1 playing");
    await expect(table).not.toContainText("Verifying…");
    await expect(table.getByRole("columnheader")).toHaveText(["#", "example · low", "example · high"]);
    // The position column's header is named for screen readers and never wraps, even at 390px.
    const position = table.getByRole("columnheader", { name: "Position" });
    expect(await position.evaluate((node) => {
      const range = document.createRange();
      range.selectNodeContents(node);
      return new Set([...range.getClientRects()].map((rect) => Math.round(rect.top))).size;
    })).toBe(1);
    const rows = table.locator("tbody tr");
    await expect(rows).toHaveCount(3);
    await expect(rows.nth(0).locator("td").nth(0)).toContainText("Win");
    await expect(rows.nth(0).locator("td").nth(0)).toContainText("Ante 8 · 24 rounds · 300 actions");
    await expect(rows.nth(0).locator("td").nth(1)).toContainText("Game loss");
    await expect(rows.nth(0).locator("td").nth(1)).toContainText("$0.10 + $0.02 held");
    const cards = scores.locator(".score-card");
    await expect(cards.last().locator('dt:has-text("Median play time") + dd')).toHaveText("50m 35s");
    await expect(cards.last().locator('dt:has-text("Longest game") + dd')).toHaveText("1h 21m");
    await expect(cards.last().locator('dt:has-text("Games timed") + dd')).toHaveText("2 / 2");
    await expect(cards.first()).not.toContainText("Median play time");
    await expect(rows.nth(0)).toContainText("Play time · 20m 30s");
    await expect(rows.nth(1)).toContainText("Play time · 1h 21m");
    await expect(rows.nth(2)).not.toContainText("Play time");
    expect(await cards.last().evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true);
    await expect(rows.nth(1).locator("td").nth(0)).toContainText("Not scored · worker_failed:episode");
    const again = rows.nth(1).locator("td").nth(1);
    await expect(again).toContainText("Win");
    await expect(again).toContainText("$0.30");
    await expect(again).not.toContainText(/Replayed|first attempt|worker_failed|\$0\.04/);
    await expect(rows.nth(2).locator("td").nth(0)).toContainText("Playing");
    await expect(rows.nth(2).locator("td").nth(1)).toContainText("Queued");
    // The table comes after the agent cards, which are unchanged.
    await expect(scores.getByRole("article")).toHaveCount(2);
    expect(await table.evaluate((node) => !!(node.compareDocumentPosition(
      document.querySelector(".score-grid")!) & Node.DOCUMENT_POSITION_PRECEDING))).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await scores.getByLabel("Benchmark launch").selectOption(one.created_at);
    await expect(table.getByRole("columnheader")).toHaveText(["#", "example · low"]);
    await expect(rows).toHaveCount(3);
    await expect(rows.nth(1)).toContainText("Game loss");
    // A complete launch's unplayed position is final: not started, never still queued.
    await expect(rows.nth(2).locator("td")).toHaveText("Not started · not scored");
  });
}

function breakdownLaunches() {
  const row = {
    agent: "player", preset: "guide", model: "example", effort: "low", planned: 3, valid: 3,
    wins: 1, game_losses: 1, other_endings: 1, synthetic: 0, win_rate: 1 / 3, paired_wins: 1,
    mean_ante: 4.7, mean_rounds: 12, mean_actions: 87, model_usd: 0.35, model_pending: false,
    paired_model_usd_per_game_range: { low: 0.1, high: 0.1 }, paired_win_rate: 0.5, on_frontier: true,
  };
  const game = (result: string, ante: number | null, model_usd: number, held_usd = 0, ending: string | null = null) =>
    ({ state: "ended", result, ending, ante, rounds: 10, actions: 50, model_usd, held_usd, settled: true, replayed: null });
  const group = { label: "2030-01-01T12:00:00Z", stake: "GOLD", games: 3, verified: true, seed: SENTINELS[0] };
  const first = { created_at: "2030-01-01T12:00:00Z", queue: "paired", stake: "GOLD", state: "complete", paired: 2,
    finished: 6, playing: 0, awaiting_import: 0, infrastructure_usd: 0.2, group,
    rows: [row, { ...row, effort: "high" }],
    positions: [
      // A response cached before the score API changed may still carry an earlier DNF.
      { position: 1, games: [{ ...game("win", 8, 0.2), replayed: {
        ending: "worker_failed:episode", model_usd: 0.9, held_usd: 0.05 } }, game("game_loss", 3, 0.3)] },
      { position: 2, games: [game("game_loss", 4, 0.1, 0.02), game("game_loss", 5, 0.1)] },
      { position: 3, games: [game("other", 2, 0.05, 0, "AGENT_ABORT"),
        game("not_scored", null, 0.03, 0, "worker_failed:episode")] }] };
  const second = { ...first, created_at: "2030-01-02T12:00:00Z", rows: [row],
    positions: [
      { position: 1, games: [game("game_loss", 6, 0.1)] },
      { position: 2, games: [game("win", 8, 0.4)] },
      { position: 3, games: [game("game_loss", 2, 0.1)] }] };
  const alone = { ...first, created_at: "2030-01-03T12:00:00Z", stake: "WHITE", rows: [row],
    group: { label: "2030-01-03T12:00:00Z", stake: "WHITE", games: 3, verified: false },
    positions: first.positions.map(({ position, games }) => ({ position, games: [games[0]] })) };
  return { game, first, second, alone };
}

test("combined results show one card per effort and no fictitious worker bill", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }), () => []);
  const { first, game } = breakdownLaunches();
  const combined = { ...first, combined: true, paired: 3, infrastructure_usd: null,
    protocol: { configuration: "same", provider: "same", tool_history: "not_recorded",
      harness: "differs", scoring_policy: "same" },
    rows: [first.rows[0], { ...first.rows[1], harness_revisions: [
      { revision: "1234abcde", games: 1 }, { revision: "2222abcde", games: 2 }] }],
    positions: first.positions.map(({ position }) => ({ position,
      games: [game("game_loss", 3, 0.1), { ...game("game_loss", 4, 0.2),
        harness_revision: position === 1 ? "1234abcde" : "2222abcde" }] })) };
  await page.route("**/api/cloud/scores", route => route.fulfill({ json: [combined] }));
  await page.goto("/#study");
  const scores = page.getByRole("region", { name: "Benchmark scores" });
  await expect(scores).toContainText("Historical comparison");
  await expect(scores).toContainText("6 games scored across 2 reasoning levels");
  await expect(scores.locator(".score-card").last()).toContainText("2222abcde · 2 games");
  const positions = scores.getByRole("table", { name: "Games by position" });
  await expect(positions.locator("tbody tr").first()).toContainText("Harness 1234abcde");
  const terms = scores.getByRole("list", { name: "Protocol across reasoning levels" });
  await expect(terms.getByRole("listitem")).toHaveText([
    "Configuration: same", "Provider: same", "Tool-history mode: not recorded",
    "Harness: differs", "Scoring policy: same"]);
  await expect(scores).not.toContainText("Worker cost pending");
  await expect(scores.locator(".score-card")).toHaveCount(2);
  await expect(positions.locator("tbody tr")).toHaveCount(3);
  await expect(page.locator(".breakdown-dot")).toHaveCount(6);
});

for (const width of [390, 1280]) {
  test(`all results compare a history and separate launches on one verified panel at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await mockStudy(page, () => ({ body: study }), () => []);
    const { first, second, game } = breakdownLaunches();
    const levels = ["medium", "none", "low", "high", "xhigh", "max"];
    const costs = [0.05, 0.004, 0.003, 0.08, 0.11, 0.28];
    const history = { ...first, combined: true, finished: 18, paired: 3,
      protocol: { configuration: "differs", harness: "differs", provider: "same", scoring_policy: "same", tool_history: "not_recorded" },
      rows: levels.map((effort) => ({ ...first.rows[0], model: "gpt-6-luna", effort, wins: 0 })),
      positions: [1, 2, 3].map((position) => ({ position, games: costs.map((cost, i) =>
        game("game_loss", [3, 1, 1, 3, 4, 4][i], cost)) })) };
    const terra = (effort: string, day: number) => ({ ...second, created_at: `2030-01-0${day}T12:00:00Z`,
      rows: [{ ...second.rows[0], model: "gpt-6.1-terra", effort, wins: effort === "low" ? 1 : 0 }],
      positions: [1, 2, 3].map((position) => ({ position, games: [effort === "low" && position === 3
        ? game("win", 8, 0.48) : game("game_loss", 4, 0.42)] })) });
    await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [terra("low", 3), terra("none", 2), history] }));
    await page.goto("/#study");
    const overview = page.getByRole("region", { name: "All results" });
    await expect(overview).toContainText("8 series · 24 games scored");
    await expect(overview).toContainText("Gold Stake · 3 shared positions");
    await expect(overview).toContainText("Harnesses and configurations differ");
    const rows = overview.locator("tbody tr");
    await expect(rows).toHaveCount(8);
    await expect(rows.first()).toContainText("gpt-6-luna none");
    await expect(rows.last()).toContainText("gpt-6.1-terra low");
    expect(await overview.locator(".table-wrap").evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true);
    const breakdown = page.getByRole("region", { name: "Model breakdown" });
    const front = breakdown.getByRole("figure", { name: "Frontier" });
    await expect(breakdown.getByRole("radio", { name: "Mean ante" })).toBeChecked();
    await expect(front.locator(".pareto-pin")).toHaveCount(8);
    await expect.poll(() => front.locator(".pareto-pin").evaluateAll((pins) => {
      const boxes = pins.map((p) => p.getBoundingClientRect());
      return boxes.every((a, i) => boxes.slice(i + 1).every((b) => Math.hypot(a.x - b.x, a.y - b.y) >= 24));
    })).toBe(true);
    await breakdown.getByText(/Compare by position/).click();
    const grid = breakdown.getByRole("table", { name: "Ante by position" });
    await expect(grid.locator("tbody td")).toHaveCount(24);
    await expect(grid.locator("tbody tr").first().locator("td")).toHaveText(["1", "1", "3", "3", "4", "4", "4", "4"]);
    await expect(grid.locator("tbody td").last()).toHaveText("Win");
    await rows.first().getByRole("button").click();
    await expect(page.getByLabel("Benchmark launch")).toHaveValue(history.created_at);
    await rows.last().getByRole("button").click();
    await expect(page.getByLabel("Benchmark launch")).toHaveValue(terra("low", 3).created_at);
    await page.getByRole("button", { name: "↑ All results" }).click();
    await expect(overview).toBeFocused();
    await expect(rows).toHaveCount(8);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  });
}

test("a six-effort history keeps positions aligned and circles readable on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockStudy(page, () => ({ body: study }), () => []);
  const { first, game } = breakdownLaunches();
  const efforts = ["medium", "none", "low", "high", "xhigh", "max"];
  const costs = [0.05, 0.004, 0.003, 0.08, 0.11, 0.28];
  const rows = efforts.map((effort, i) => ({ ...first.rows[0], effort, model: "gpt-6-luna", wins: 0, win_rate: 0,
    paired_wins: 0, paired_win_rate: 0, paired_model_usd_per_game_range: { low: costs[i], high: costs[i] },
    on_frontier: effort === "low" }));
  const card = { ...first, combined: true, paired: 3, finished: 18, rows,
    protocol: { configuration: "differs", provider: "same", tool_history: "not_recorded", harness: "differs", scoring_policy: "same" },
    positions: [1, 2, 3].map((position) => ({ position, games: costs.map((cost, i) =>
      game("game_loss", [3, 1, 1, 3, 4, 4][i], cost)) })) };
  await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [card] }));
  await page.goto("/#study");
  const scores = page.getByRole("region", { name: "Benchmark scores" });
  const summary = scores.getByRole("table", { name: "Results by reasoning effort" });
  const markers = summary.locator(".breakdown-key");
  await expect(markers).toHaveCount(6);
  const styles = await markers.evaluateAll((nodes) => nodes.map((node) => getComputedStyle(node).backgroundImage));
  for (const [i, fill] of styles.entries()) expect(fill).toContain(i * 20 + "%");
  const positions = scores.getByRole("table", { name: "Games by position" });
  await expect(positions.getByRole("columnheader").nth(3)).toContainText("medium");
  await expect(positions.locator("tbody tr").first().locator("td").nth(2)).toContainText("Ante 3");
  const graph = scores.getByRole("figure", { name: "Pareto front" });
  await expect(graph).toContainText("Mean ante");
  await expect(graph.locator("svg")).toHaveCount(1);
  await expect(graph.locator(".pareto-pin")).toHaveText(["2", "1", "3", "4", "5", "6"]);
  await expect.poll(() => graph.locator(".pareto-pin").evaluateAll((pins) => {
    const boxes = pins.map((pin) => pin.getBoundingClientRect());
    return boxes.every((a, i) => boxes.slice(i + 1).every((b) => Math.hypot(a.x - b.x, a.y - b.y) >= 24));
  })).toBe(true);
  await scores.getByRole("button", { name: "Win rate", exact: true }).click();
  await expect(graph.locator("svg")).toHaveCount(0);
  await expect(graph.locator(".pareto-pin[data-front=true]")).toHaveText("2");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("a named harness revision qualifies the harness term as a note", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }), () => []);
  const { first } = breakdownLaunches();
  const same = { configuration: "same", provider: "same", tool_history: "same", harness: "same",
    scoring_policy: "same" };
  const card = { ...first, combined: true, paired: 3, infrastructure_usd: null, protocol: same,
    rows: [first.rows[0], { ...first.rows[1], harness_revisions: [
      { revision: "1234abcde", games: 1 }, { revision: "2222abcde", games: 2 }] }] };
  await page.route("**/api/cloud/scores", route => route.fulfill({ json: [card] }));
  await page.goto("/#study");
  const terms = page.getByRole("list", { name: "Protocol across reasoning levels" });
  const harness = terms.getByRole("listitem").nth(3);
  await expect(harness).toHaveText("Harness: same, with a named revision; totals pooled across its commits");
  await expect(harness).toHaveClass(/protocol-note/);
  // Without a revision the same term reads plainly.
  await page.route("**/api/cloud/scores", route => route.fulfill({ json: [{ ...card, rows: first.rows }] }));
  await page.reload();
  await expect(harness).toHaveText("Harness: same");
  await expect(harness).not.toHaveClass(/protocol-note/);
});

test("each named revision shows its own scored games and spend, under a pooled label", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }), () => []);
  const { first } = breakdownLaunches();
  const same = { configuration: "same", provider: "same", tool_history: "same", harness: "same",
    scoring_policy: "same" };
  const card = { ...first, combined: true, paired: 3, infrastructure_usd: null, protocol: same,
    rows: [first.rows[0], { ...first.rows[1], harness_revisions: [
      { revision: "1234abcde", games: 1, model_usd: 0.1, held_usd: 0 },
      { revision: "2222abcde", games: 2, model_usd: 0.5, held_usd: 0.05 },
      { revision: "3333abcde", games: 3, model_usd: null, held_usd: 0 },
      { revision: "4444abcde", games: 0, model_usd: 0, held_usd: 0 }] }] };
  await page.route("**/api/cloud/scores", route => route.fulfill({ json: [card] }));
  await page.goto("/#study");
  const revised = page.locator(".score-card").last();
  await expect(revised).toContainText("Totals pooled across these harness revisions");
  // A held charge shows apart, and a spend no record measured reads as unknown, never $0.
  await expect(revised.locator(".revision-line")).toHaveText([
    "1234abcde · 1 game · $0.10 measured",
    "2222abcde · 2 games · $0.50 measured · $0.05 held",
    "3333abcde · 3 games · spend not recorded", "4444abcde · 0 games"]);
  const terms = page.getByRole("list", { name: "Protocol across reasoning levels" });
  await expect(terms.getByRole("listitem").nth(3)).toHaveText("Harness: same, with a named revision; totals pooled across its commits");
});

test("a pooled spend with an unrecorded revision reads as recorded so far, never the full bill", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }), () => []);
  const { first } = breakdownLaunches();
  const same = { configuration: "same", provider: "same", tool_history: "same", harness: "same",
    scoring_policy: "same" };
  const pooled = (lines: object[]) => ({ ...first, combined: true, paired: 3, infrastructure_usd: null,
    state: "complete", protocol: same, rows: [first.rows[0], { ...first.rows[1], harness_revisions: lines }] });
  const spend = () => page.locator(".score-card").last().locator("dt:text-is('Scored model spend') + dd");
  await page.route("**/api/cloud/scores", route => route.fulfill({ json: [pooled([
    { revision: "1234abcde", games: 1, model_usd: 0.35, held_usd: 0 },
    { revision: "3333abcde", games: 2, model_usd: null, held_usd: 0 }])] }));
  await page.goto("/#study");
  await expect(spend()).toHaveText("$0.35 recorded so far");
  // Every revision recorded, or one with no scored games: the figure reads as before.
  await page.route("**/api/cloud/scores", route => route.fulfill({ json: [pooled([
    { revision: "1234abcde", games: 1, model_usd: 0.35, held_usd: 0 },
    { revision: "4444abcde", games: 0, model_usd: 0, held_usd: 0 }])] }));
  await page.reload();
  await expect(spend()).toHaveText("$0.35");
});

for (const width of [390, 1280]) {
  test(`model breakdown compares every agent on one stake and game set at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await mockStudy(page, () => ({ body: study }), () => []);
    const { first, second, alone } = breakdownLaunches();
    await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [alone, second, first] }));
    await page.goto("/#study");
    const breakdown = page.getByRole("region", { name: "Model breakdown" });
    const picker = breakdown.getByLabel("Stake and games");
    await expect(picker.locator("option")).toHaveCount(2);
    await expect(picker.locator("option:checked")).toHaveText("Gold Stake · 3 games · from 01 Jan 2030 · example");
    const series = breakdown.getByRole("group", { name: "Series" }).getByRole("checkbox");
    await expect(series).toHaveCount(3);
    await expect(series.nth(0)).toBeChecked();
    const low = "example · low · 01 Jan 2030, 12:00";
    await expect(breakdown.getByRole("group", { name: "Series" })).toContainText(low);
    await expect(breakdown.getByRole("group", { name: "Series" })).toContainText("example · low · 02 Jan 2030, 12:00");

    // 1. Frontier: positions 1 and 2 only, since the high series didn't score position 3.
    const front = breakdown.getByRole("figure", { name: "Frontier" });
    await expect(front).toContainText("2 shared games");
    await expect(breakdown.getByRole("radio", { name: "Win rate" })).toBeChecked();
    await expect(front.locator(".pareto-pin")).toHaveCount(3);
    await expect(front.locator(".pareto-pin[data-front=true]")).toHaveCount(1);
    const cheapest = front.locator(".pareto-agents button").first();
    await expect(cheapest).toContainText(low);
    await expect(cheapest).toContainText("$0.15–$0.16 per game · 50% wins");
    await expect(cheapest).toContainText("High end includes held charges");
    await breakdown.getByRole("radio", { name: "Mean ante" }).check();
    await expect(cheapest).toContainText("mean ante 6");

    // 2. How far runs get: every scored game of each series.
    const reach = breakdown.getByRole("figure", { name: "How far runs get" });
    await expect(reach.locator("path[data-series]")).toHaveCount(3);
    await expect(reach.locator("path[data-series]").first()).toHaveAttribute("aria-label", /ante 4 67%.*win 33%/);
    await expect(reach).toContainText("3 scored games");
    // A share axis and an ante axis whose labels sit on the steps; each series has its own
    // dash and a numbered end marker, so lines tell apart without the legend.
    await expect(reach.locator(".pareto-y span")).toHaveText(["0%", "25%", "50%", "75%", "100%"]);
    await expect(reach.locator(".pareto-x span")).toHaveText(["1", "2", "3", "4", "5", "6", "7", "8", "Win"]);
    await expect(reach.locator(".pareto-x").nth(3)).toHaveAttribute("style", /left: 37.5%/);
    await expect(reach).toContainText("Share of scored games");
    await expect(reach).toContainText("Ante reached");
    const dashes = await reach.locator("path[data-series]").evaluateAll((paths) => paths.map((path) => path.getAttribute("stroke-dasharray") ?? ""));
    expect(new Set(dashes).size).toBe(3);
    await expect(reach.locator(".breakdown-end")).toHaveText(["1", "2", "3"]);

    // 3. How runs end.
    const ends = breakdown.getByRole("figure", { name: "How runs end" });
    await expect(ends.locator("[aria-label='Agent stop 1']")).toHaveCount(1);
    await expect(ends.locator("[aria-label='Not scored 1']")).toHaveCount(1);
    await expect(ends.locator("[aria-label='Game loss 2']")).toHaveCount(2);

    // 4. Cost against progress: one dot per scored game, held charges marked at the high end.
    const dots = breakdown.getByRole("figure", { name: "Cost against progress" });
    await expect(dots.locator(".breakdown-dot")).toHaveCount(8);
    await expect(dots.locator(".breakdown-dot[data-held=true]")).toHaveCount(1);
    await expect(dots.locator(".breakdown-dot[data-held=true]")).toHaveAttribute("aria-label", /\$0\.12 .*ante 4/);
    await expect(dots).toContainText("8 scored games");
    await expect(dots.locator(".pareto-y span")).toHaveText(["1", "2", "3", "4", "5", "6", "7", "8", "Win"]);
    await expect(dots.locator(".pareto-x span")).toHaveText(["$0.00", "$0.10", "$0.20", "$0.30", "$0.40"]);
    await expect(dots).toContainText("Ante reached");
    await expect(dots).toContainText("Model cost per game, high end (USD)");

    // 5. Head to head, on the shared games, for each pair.
    const pairs = breakdown.getByRole("figure", { name: "Head to head" });
    await expect(pairs).toContainText("2 shared games");
    await expect(pairs.locator(".study-histogram")).toHaveCount(3);
    await expect(pairs.locator(".study-histogram").first()).toContainText("Tied");

    // One series: no head to head.
    await series.nth(1).uncheck();
    await series.nth(2).uncheck();
    await expect(breakdown.getByRole("figure", { name: "Head to head" })).toHaveCount(0);
    await expect(front.locator(".pareto-pin")).toHaveCount(1);
    await expect(front).toContainText("3 shared games");

    await picker.selectOption({ label: "White Stake · 3 games · from 03 Jan 2030 (not verified) · example" });
    await expect(breakdown).toContainText("couldn’t be checked");
    await expect(series).toHaveCount(1);
    // The per-launch view above is unchanged.
    await expect(page.getByRole("figure", { name: "Pareto front" })).toBeVisible();
    expect(await page.locator("html").innerHTML()).not.toContain(SENTINELS[0]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  });
}

test("model breakdown frontier defaults to mean ante while no series has a win", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }), () => []);
  const { game, first } = breakdownLaunches();
  const lost = { ...first, positions: first.positions.map(({ position, games }) =>
    ({ position, games: games.map((each) => each.result === "win" ? game("game_loss", 7, 0.2) : each) })) };
  await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [lost] }));
  await page.goto("/#study");
  const breakdown = page.getByRole("region", { name: "Model breakdown" });
  await expect(breakdown.getByRole("radio", { name: "Mean ante" })).toBeChecked();
  const front = breakdown.getByRole("figure", { name: "Frontier" });
  await expect(front).toContainText("Mean ante");
  await expect(front.locator(".pareto-agents button").first()).toContainText("mean ante 5.5");
});

test("model breakdown leaves a scored game of unknown depth out of every depth comparison", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockStudy(page, () => ({ body: study }), () => []);
  const { game, first } = breakdownLaunches();
  // Position 4: series 1 lost at an unknown ante. Position 5: series 1 won with no ante recorded.
  const unknown = { ...first, group: { ...first.group, games: 5 }, positions: [...first.positions,
    { position: 4, games: [game("game_loss", null, 0.1), game("game_loss", 6, 0.1)] },
    { position: 5, games: [game("win", null, 0.3), game("game_loss", 5, 0.2)] }] };
  await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [unknown] }));
  await page.goto("/#study");
  const breakdown = page.getByRole("region", { name: "Model breakdown" });

  // Win rate still counts every shared scored game; mean ante only those with a known depth.
  const front = breakdown.getByRole("figure", { name: "Frontier" });
  const low = front.locator(".pareto-agents button", { hasText: "· low ·" });
  await expect(breakdown.getByRole("radio", { name: "Win rate" })).toBeChecked();
  await expect(front).toContainText("4 shared games");
  await expect(low).toContainText("50% wins");
  await breakdown.getByRole("radio", { name: "Mean ante" }).check();
  await expect(front).toContainText("3 shared games, scored with a known ante by every shown series.");
  await expect(low).toContainText("mean ante 6.667");
  // A mean that doesn't land on a cent shows in whole cents.
  await expect(low).toContainText("$0.20–$0.21 per game");
  // The frontier keeps each series' own number, though its cards are ordered by cost.
  await expect(low.locator(".pareto-number")).toHaveText("1");
  await expect(front.locator(".pareto-agents button", { hasText: "· high ·" }).locator(".pareto-number")).toHaveText("2");
  await expect(front.locator(".pareto-pin")).toHaveText(["2", "1"]);

  // How runs end keeps the game.
  const ends = breakdown.getByRole("figure", { name: "How runs end" });
  await expect(ends.locator(".breakdown-ends").first()).toContainText("5 final games");

  // How far runs get counts known depths and says how many it left out.
  const reach = breakdown.getByRole("figure", { name: "How far runs get" });
  await expect(reach.locator(".breakdown-legend li").first()).toContainText("4 scored games, 1 with an unknown ante left out");
  // A legend line that wraps keeps its marker and line sample at full size.
  for (const mark of [".breakdown-key", ".breakdown-dash"]) {
    const box = await reach.locator(".breakdown-legend li").first().locator(mark).boundingBox();
    expect(box!.width).toBeGreaterThanOrEqual(18);
  }

  // Cost against progress: no dot for the unknown depth, and the caption counts it; the win
  // without an ante keeps its Win marker.
  const dots = breakdown.getByRole("figure", { name: "Cost against progress" });
  await expect(dots.locator(".breakdown-dot")).toHaveCount(8);
  await expect(dots).toContainText("1 left out with an unknown ante");
  await expect(dots.locator(".breakdown-dot[aria-label^='$0.30 model cost, ante 8, won']")).toHaveAttribute("style", /bottom: 100%/);
  await expect(dots.locator(".breakdown-dot[aria-label*='ante 0']")).toHaveCount(0);

  // Head to head compares only games whose depth both series know.
  const pairs = breakdown.getByRole("figure", { name: "Head to head" });
  await expect(pairs).toContainText("3 shared games with a known ante");
  await expect(pairs.locator(".bar-row").nth(0)).toContainText("2");
  await expect(pairs.locator(".bar-row").nth(1)).toContainText("1");
  await expect(pairs.locator(".bar-row").nth(2)).toContainText("0");
});

test("model breakdown cost axes keep distinct ticks and dot costs at sub-cent steps", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }), () => []);
  const { game, first } = breakdownLaunches();
  // The most expensive game costs $0.016, so the axes step by half a cent.
  const small = { ...first, positions: [
    { position: 1, games: [game("win", 8, 0.004), game("game_loss", 3, 0.016)] },
    { position: 2, games: [game("game_loss", 4, 0.009), game("game_loss", 5, 0.012)] },
    { position: 3, games: [game("game_loss", 2, 0.014), game("game_loss", 6, 0.011)] }] };
  await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [small] }));
  await page.goto("/#study");
  const breakdown = page.getByRole("region", { name: "Model breakdown" });
  const halfCents = ["$0.000", "$0.005", "$0.010", "$0.015", "$0.020"];
  await expect(breakdown.getByRole("figure", { name: "Frontier" }).locator(".pareto-x span")).toHaveText(halfCents);
  const dots = breakdown.getByRole("figure", { name: "Cost against progress" });
  await expect(dots.locator(".pareto-x span")).toHaveText(halfCents);
  const costs = await dots.locator(".breakdown-dot").evaluateAll((all) => all.map((dot) => dot.getAttribute("aria-label")!.split(" ")[0]));
  expect(costs).toHaveLength(6);
  expect(new Set(costs).size).toBe(6);
});

test("model breakdown keeps a series with no known depth in the reach legend", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }), () => []);
  const { game, first } = breakdownLaunches();
  const depthless = { ...first, positions: [
    { position: 1, games: [game("win", 8, 0.2), game("game_loss", null, 0.3)] },
    { position: 2, games: [game("game_loss", 4, 0.1), game("game_loss", null, 0.1)] },
    { position: 3, games: [game("game_loss", 2, 0.05), game("game_loss", null, 0.1)] }] };
  await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [depthless] }));
  await page.goto("/#study");
  const reach = page.getByRole("region", { name: "Model breakdown" }).getByRole("figure", { name: "How far runs get" });
  await expect(reach.locator("path[data-series]")).toHaveCount(1);
  await expect(reach.locator(".breakdown-end")).toHaveText(["1"]);
  const legend = reach.locator(".breakdown-legend li");
  await expect(legend).toHaveCount(2);
  await expect(legend.nth(1).locator(".breakdown-key")).toHaveText("2");
  await expect(legend.nth(1)).toContainText("3 scored games, none with a known ante");
});

test("agents at one plotted point share a marker and keep their own cost ranges", async ({ page }) => {
  await mockStudy(page, () => ({ body: study }), () => []);
  const row = {
    agent: "player", preset: "guide", model: "example", effort: "low", planned: 2, valid: 2,
    wins: 1, game_losses: 1, other_endings: 0, synthetic: 0, win_rate: 0.5, paired_wins: 1,
    mean_ante: 5, mean_rounds: 12, mean_actions: 87, model_usd: 1, model_pending: false,
    paired_model_usd_per_game_range: { low: 0.5, high: 0.75 }, paired_win_rate: 0.5, on_frontier: true,
  };
  const launch = { created_at: study.computed_at, queue: "paired", state: "stopped", paired: 2,
    infrastructure_usd: 0.09, rows: [row, { ...row, effort: "high", paired_model_usd_per_game_range: { low: 0.25, high: 0.75 } }] };
  await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [launch] }));
  await page.goto("/#study");
  const graph = page.getByRole("figure", { name: "Pareto front" });
  // Same high end and win rate: one marker, painted for both agents, so neither hides the other.
  await expect(graph.locator(".pareto-pin")).toHaveCount(1);
  await expect(graph.locator(".pareto-pin")).toHaveCSS("background-image", /conic-gradient/);
  const both = graph.locator(".pareto-agents button");
  await expect(both).toHaveCount(1);
  await expect(both).toContainText("example · low");
  await expect(both).toContainText("example · high");
  await expect(both).toContainText("$0.50–$0.75 per game");
  await expect(both).toContainText("$0.25–$0.75 per game");
  await expect(both).toContainText("50% wins");
  await expect(graph.locator(".pareto-pin")).toHaveAttribute("aria-label", /\$0\.50–\$0\.75.*\$0\.25–\$0\.75/);
});

test("model colors persist across releases and reasoning efforts", async ({ page }) => {
  const published = { ...study, models: [{ ...study.models[0], model: "claude-sonnet-5-5" }] };
  await mockStudy(page, () => ({ body: published }));
  const row = {
    agent: "player", model: "gpt-6-luna", effort: "low", planned: 2, valid: 2, wins: 1,
    game_losses: 1, other_endings: 0, synthetic: 0, win_rate: 0.5, paired_wins: 1,
    mean_ante: 5, mean_rounds: 12, mean_actions: 87, model_usd: 1, model_pending: false,
    paired_model_usd_per_game_range: { low: 0.5, high: 0.5 }, paired_win_rate: 0.5, on_frontier: true,
  };
  const models = ["gpt-6-luna", "gpt-6-sol", "gpt-6-terra", "gpt-6-astra",
    "claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"];
  const rows = [...models.map((model) => ({ ...row, model })),
    { ...row, model: "gpt-5.6-luna" }, { ...row, model: "claude-fable-5-1" },
    { ...row, model: "anthropic/claude-sonnet-5-5-20261008", effort: "high" }];
  const launch = { created_at: study.computed_at, queue: "paired", state: "complete",
    paired: 2, infrastructure_usd: 0.09, rows: rows.map((r, i) => ({ ...r, preset: "agent-" + i })) };
  await page.route("**/api/cloud/scores", (route) => route.fulfill({ json: [launch] }));
  await page.goto("/#study");
  const rates = page.locator(".score-rate strong");
  await expect(rates).toHaveCount(rows.length);
  const colors = await rates.evaluateAll((items) => items.map((e) => getComputedStyle(e).color));
  expect(colors[0]).toBe(colors[8]);
  expect(colors[4]).toBe(colors[9]);
  const tones = colors.map((color) => color.match(/[\d.]+/g)!.map(Number));
  expect(colors[10]).toBe(colors[6]);
  expect(new Set(tones.map((tone) => tone[2])).size).toBe(models.length);
  const report = page.getByRole("region", { name: "Model claude-sonnet-5-5 · high reasoning" });
  await expect(report.locator("h2")).toHaveCSS("color", colors[10]);
  await expect(report.locator(".bar").first()).toHaveCSS("background-color", colors[10]);
});
