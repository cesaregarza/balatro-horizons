import { expect, test, type Page } from "@playwright/test";

const longRunId = "run-with-a-very-long-identifier-that-would-widen-a-table-0123456789";
const report = {
  read_at: "2026-11-24T18:30:05+00:00",
  launches: "REFUSED",
  refusals: ["CLEANUP_UNVERIFIED"],
  alerts: [{
    code: "CLEANUP_UNVERIFIED", run_id: longRunId, droplet_id: null, since: "2026-11-24T17:45:00+00:00",
    message: `Cleanup of run ${longRunId} is unverified. New launches are refused until a later sweep verifies its Droplets are gone.`,
  }],
  inventory: { complete: false, checked_at: "2026-11-24T18:29:00+00:00" },
  budget_usd: { total: 10, remaining: 9.3, worst_case_per_run: 0.252 },
  runs: [
    { run_id: longRunId, state: "cleanup_unverified", created_at: "2026-11-24T13:00:00+00:00", deadline: "2026-11-24T17:00:00+00:00", teardown_reason: "deadline", result: "deadline", cost_usd: 0.252, reserved_usd: 0.252, settled_usd: null },
    // The worker went down pending its game's import; the game's own result is what shows.
    { run_id: "r1", state: "torn_down", created_at: "2026-11-23T10:00:00+00:00", deadline: "2026-11-23T14:00:00+00:00", teardown_reason: "import_pending", result: "succeeded", cost_usd: 0.0505, reserved_usd: 0.252, settled_usd: 0.0505 },
  ],
};
const quiet = { ...report, launches: "ALLOWED", refusals: [], alerts: [], inventory: null, runs: [] };

async function mockCloud(page: Page, answer: () => { status?: number; body: unknown }) {
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/bootstrap") return route.fulfill({ json: { operator_token: "mock", config: { workbench: false, models: {}, model_capabilities: {}, budgets: {} }, workbench: false, view_only: false, paid_credentials: {} } });
    if (path === "/api/cloud/status") { const { status = 200, body } = answer(); return route.fulfill({ status, json: body }); }
    if (["/api/episodes", "/api/panels", "/api/batches"].includes(path)) return route.fulfill({ json: [] });
    if (path === "/api/operator/status") return route.fulfill({ json: { running: false, active_episode: null, episodes: [], error: null } });
    return route.fulfill({ json: {} });
  });
}

test("phone cloud screen shows alerts first, absolute times and no sideways scroll", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockCloud(page, () => ({ body: report }));
  await page.goto("/");
  const cloudTab = page.getByRole("navigation").getByRole("button", { name: "Cloud Workers", exact: true });
  await expect(cloudTab).toBeVisible();
  await cloudTab.click();
  await expect(page).toHaveURL(/#cloud$/);
  await expect(page.getByRole("heading", { name: "Cloud Workers", level: 1 })).toBeVisible();
  const alert = page.getByRole("alert");
  await expect(alert).toContainText("Cleanup of run");
  await expect(alert).toContainText(/17:45:00 UTC/);
  const alertBox = await alert.boundingBox();
  const budgetBox = await page.getByRole("heading", { name: "Budget" }).boundingBox();
  expect(alertBox!.y).toBeLessThan(budgetBox!.y);
  await expect(page.getByRole("region", { name: "Launches" })).toContainText("Launches are refused");
  await expect(page.getByRole("region", { name: "Launches" })).toContainText("CLEANUP_UNVERIFIED");
  await expect(page.getByRole("region", { name: "Launches" })).toContainText("Launches from the dashboard are off.");
  await expect(page.getByRole("region", { name: "Start games" })).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Launches" })).toContainText("estimates from the hourly price");
  const budget = page.getByRole("region", { name: "Budget" });
  await expect(budget).toContainText("$10.0000");
  await expect(budget).toContainText("$9.3000");
  await expect(budget).toContainText("$0.2520");
  await expect(page.getByRole("region", { name: "Inventory" })).toContainText(/incomplete.*18:29:00 UTC|18:29:00 UTC.*incomplete/);
  const finished = page.getByRole("row", { name: /^r1 / });
  await expect(finished).toContainText("torn_down");
  await expect(finished).toContainText("succeeded");
  await expect(finished).not.toContainText("import_pending");
  await expect(finished).toContainText("$0.0505");
  await expect(finished).toContainText(/23 Nov 2026, 14:00:00 UTC/);
  await expect(page.getByText(/Read by the server at 24 Nov 2026, 18:30:05 UTC/)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("busy slots only block new launches and live calls and moves are separate", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const live = { state: "playing", variant: 0, model_usd: 0.02, last_progress_at: report.read_at };
  await mockCloud(page, () => ({ body: {
    ...quiet, launches: "REFUSED", refusals: ["CONCURRENCY_LIMIT"],
    benchmarks: [{
      state: "running", queue: "full", created_at: report.read_at, workers: 2, live: 2,
      model_usd: 0.04, model_cap_usd: 30, infrastructure_usd: 0.1, cap_scope: "run",
      variants: [{ preset: "luna", model: "gpt-6-luna", effort: "high" }],
      games: [
        { ...live, number: 1, worker: 1, seed_number: 1, actions: 11, paid_calls: 14 },
        { ...live, number: 2, worker: 2, seed_number: 2, actions: null, paid_calls: 1 },
      ],
    }],
  } }));
  await page.goto("/#cloud");
  await expect(page.getByRole("heading", { name: "All worker slots are in use" })).toBeVisible();
  await expect(page.getByText(/Active benchmarks can reuse/)).toBeVisible();
  const history = page.getByRole("region", { name: "Benchmark history" });
  await expect(history).toContainText("playing · 11 actions · 14 calls · Heartbeat");
  await expect(history).toContainText("playing · 1 call · Heartbeat");
  await expect(history).not.toContainText("0 actions");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("draining after a failed reset distinguishes untouched games", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const ended = { state: "ended", number: 1, seed_number: 1, variant: null };
  await mockCloud(page, () => ({ body: { ...quiet, benchmarks: [{
    state: "draining", queue: "full", stake: "GOLD", created_at: report.read_at, workers: 2, live: 1,
    reason: "RESET_PROOF_UNITS", model_usd: 0, model_cap_usd: 30, infrastructure_usd: 0.1,
    variants: [], games: [ended, { ...ended, state: "not_run", number: 2, seed_number: 2 }],
  }] } }));
  await page.goto("/#cloud");
  const history = page.getByRole("region", { name: "Benchmark history" });
  await expect(history).toContainText("Gold Stake · 1 / 2 games");
  await expect(history).toContainText("1 never started");
  await expect(history).toContainText("New assignments stopped.");
  await expect(history).toContainText("RESET_PROOF_UNITS");
  await expect(history).not.toContainText("queued");
});

test("paused assignments keep active games and pending results visible", async ({ page }) => {
  await page.clock.install();
  await page.setViewportSize({ width: 390, height: 844 });
  const run = {
    state: "draining", queue: "full", stake: "GOLD", created_at: report.read_at, workers: 2, live: 1,
    reason: "RESET_PROOF_KERNEL_KEYS", model_usd: 0.3, model_cap_usd: 30, infrastructure_usd: 0.1,
    variants: [{ preset: "luna", model: "gpt-6-luna", effort: "high" }],
    games: [
      { number: 1, variant: 0, seed_number: 1, state: "ended", result: "import_pending" },
      { number: 2, variant: 0, seed_number: 2, state: "playing", actions: 103, worker: 2 },
      { number: 3, variant: 0, seed_number: 3, state: "not_run" },
    ],
  };
  let current = run;
  await mockCloud(page, () => ({ body: { ...quiet, benchmarks: [current,
    { ...run, archived: true, created_at: "2025-01-01T00:00:00Z", reason: "RESET_UNVERIFIED" }] } }));
  await page.goto("/#cloud");
  const history = page.getByRole("region", { name: "Benchmark history" });
  await expect(history).toContainText("Finishing 1 active game");
  await expect(history).toContainText("Verifying 1 result");
  current = { ...run, games: [{ ...run.games[0], result: "succeeded", outcome: "WIN", scored: true, model_usd: 0.2 }, ...run.games.slice(1)] };
  await page.clock.fastForward(5100);
  await expect(history).toContainText("1 won · 0 lost · 1 active");
  await expect(history.getByRole("article").first()).not.toContainText("Verifying");
  await expect(history).toContainText("103 actions");
  await expect(history).not.toContainText("RESET_UNVERIFIED");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("a completed benchmark keeps an earlier stop reason in its history", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockCloud(page, () => ({ body: { ...quiet, benchmarks: [{
    state: "complete", queue: "full", stake: "GOLD", created_at: report.read_at, workers: 2, live: 0,
    reason: "MODEL_RUN_CAP", model_usd: 0.3, model_cap_usd: 30, infrastructure_usd: 0.1,
    variants: [], games: [{ number: 1, seed_number: 1, state: "ended", scored: true, variant: null }],
  }] } }));
  await page.goto("/#cloud");
  const history = page.getByRole("region", { name: "Benchmark history" });
  await expect(history).toContainText("1 / 1 games · complete");
  await expect(history).not.toContainText("Remaining games were skipped");
  await history.getByText("Game records").click();
  await expect(history.getByText("Earlier stop · MODEL_RUN_CAP")).toBeVisible();
});

test("a queued restart keeps every earlier attempt in game records on mobile", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockCloud(page, () => ({ body: { ...quiet, benchmarks: [{
    state: "running", queue: "full", stake: "GOLD", created_at: report.read_at, workers: 2, live: 1,
    model_usd: 0.2, model_cap_usd: 30, infrastructure_usd: 0.1,
    variants: [{ preset: "luna", model: "gpt-6-luna", effort: "high" }],
    games: [{ number: 1, variant: 0, seed_number: 1, state: "queued",
      previous: [{ attempt: 1, role: "replaced", worker: 1, actions: 99, paid_calls: 121, model_usd: 0.15, outcome: "INFRASTRUCTURE_FAILURE" },
        { attempt: 2, role: "replaced", worker: 2, actions: 27, paid_calls: 9, model_usd: 0.05, outcome: null, ending: "worker_reset_failed" },
        { attempt: 3, role: "replaced", worker: null, state: null, actions: 0, paid_calls: 0, model_usd: 0, outcome: null, ending: "never_started" }] }],
  }] } }));
  await page.goto("/#cloud");
  const history = page.getByRole("region", { name: "Benchmark history" });
  await expect(history).toContainText("Seed #1 · Restart queued");
  await expect(history).toContainText("Model $0.20");
  await expect(history.getByText(/Infrastructure failure after 99 actions/)).toBeHidden();
  await history.getByText("Game records").click();
  await expect(history.getByText(/Infrastructure failure after 99 actions/)).toBeVisible();
  await expect(history).toContainText("Game #1 · First attempt · Worker 1 · Infrastructure failure after 99 actions · 121 calls · $0.15 measured · replaced");
  // An attempt with no result is named by how it ended.
  await expect(history).toContainText("Game #1 · Attempt 2 · Worker 2 · worker reset failed, no result after 27 actions · 9 calls · $0.05 measured · replaced");
  // An attempt stopped before its machine or game existed shows as never started.
  await expect(history).toContainText("Game #1 · Attempt 3 · Never started");
  await expect(history).not.toContainText("Attempt 3 · Worker");
  await expect(history).toContainText("0 / 1 games");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("game records list a redo the original's result outlived, by its own outcome", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockCloud(page, () => ({ body: { ...quiet, benchmarks: [{
    state: "running", queue: "full", stake: "GOLD", created_at: report.read_at, workers: 3, live: 1,
    model_usd: 0.3, model_cap_usd: 30, infrastructure_usd: 0.1,
    variants: [{ preset: "sample", model: "example", effort: "high" }],
    games: [{ number: 1, variant: 0, seed_number: 1, state: "ended", outcome: "GAME_LOSS", actions: 7, scored: true,
      previous: [{ attempt: 2, role: "extra", worker: 2, state: "ended", actions: 40, paid_calls: 12, model_usd: 0.1,
        outcome: "WIN", ending: null },
      { attempt: 3, role: "extra", worker: 3, state: "playing", actions: 12, paid_calls: 3, model_usd: 0.02,
        outcome: null, ending: null }] }],
  }] } }));
  await page.goto("/#cloud");
  const history = page.getByRole("region", { name: "Benchmark history" });
  await history.getByText("Game records").click();
  // An extra with a result of its own says why it isn't scored; one still playing counts as active.
  await expect(history).toContainText("Game #1 · Attempt 2 · Worker 2 · Win after 40 actions · 12 calls · $0.10 measured · extra, not scored: the first result stands");
  await expect(history).toContainText("Game #1 · Attempt 3 · Worker 3 · playing after 12 actions · 3 calls · $0.02 measured · extra, not scored");
  await expect(history).toContainText("0 won · 1 lost · 1 active");
  await expect(history).toContainText("1 worker live · 3 total");
  await expect(history).not.toContainText("First attempt");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("nothing recorded is said plainly while launches and the budget still show", async ({ page }) => {
  await mockCloud(page, () => ({ body: quiet }));
  await page.goto("/#cloud");
  await expect(page.getByText("No cloud runs are recorded yet.")).toBeVisible();
  await expect(page.getByRole("region", { name: "Launches" })).toContainText("Launches are allowed");
  await expect(page.getByRole("region", { name: "Budget" })).toContainText("$9.3000");
  await expect(page.getByText("The inventory has not been read yet.")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
});

for (const code of ["CLOUD_LEDGER_UNREADABLE", "CLOUD_SETTINGS_INVALID"]) {
  test(`${code} is an error with its code, never an empty list`, async ({ page }) => {
    await mockCloud(page, () => ({ status: 503, body: { error: code } }));
    await page.goto("/#cloud");
    await expect(page.getByRole("alert")).toContainText(code);
    await expect(page.getByText("No cloud runs are recorded yet.")).toHaveCount(0);
    await expect(page.getByRole("region", { name: "Launches" })).toHaveCount(0);
  });
}

test("the screen keeps refreshing and shows when the server last read the records", async ({ page }) => {
  let reads = 0;
  await mockCloud(page, () => {
    reads += 1;
    return { body: reads === 1 ? report : { ...report, alerts: [], read_at: "2026-11-24T18:30:10+00:00", runs: [] } };
  });
  await page.goto("/#cloud");
  await expect(page.getByText(/Read by the server at 24 Nov 2026, 18:30:05 UTC/)).toBeVisible();
  await expect(page.getByText(/Read by the server at 24 Nov 2026, 18:30:10 UTC/)).toBeVisible({ timeout: 15000 });
  await expect(page.getByText("No cloud runs are recorded yet.")).toBeVisible();
  expect(reads).toBeGreaterThanOrEqual(2);
});
