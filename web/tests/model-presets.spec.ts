import { test, expect, type Locator, type Page } from "@playwright/test";
import { providerName, type ModelConfig } from "../src/modelSelection";
import { awaitIdleWorker } from "./runHelpers";

const PRESETS = [
  "Claude Fable 5.2 · Anthropic", "Claude Fable 5.1 · Anthropic", "Claude Opus 5.5 · Anthropic",
  "Claude Sonnet 5.5 · Anthropic", "Claude Haiku 5.5 · Anthropic",
  "GPT-6.2 Astra · OpenAI", "GPT-6.2 Sol · OpenAI", "GPT-6.1 Terra · OpenAI",
  "GPT-6.1 Sol · OpenAI", "GPT-6 Sol · OpenAI", "GPT-6 Luna · OpenAI",
];

test("one preset list offers every model, and a saved GPT-6.2 Sol preset is launchable", async ({ page }) => {
  const bootstrap = await (await page.request.get("/api/bootstrap")).json();
  await awaitIdleWorker(page, bootstrap.operator_token);
  const headers = { "X-BH-Operator": bootstrap.operator_token };
  const original = bootstrap.config;
  const launches: unknown[] = [];
  await page.route("**/api/runs", async (route) => {
    launches.push(route.request().postDataJSON());
    await route.fulfill({ status: 409, json: { detail: "UNEXPECTED_RUN" } });
  });
  try {
    await page.goto("/");
    await page.getByRole("button", { name: "Models & budgets", exact: true }).click();
    const preset = page.getByLabel("Preset", { exact: true });
    await expect(preset.locator("option:not([disabled])")).toHaveText(PRESETS);
    await expect(page.getByText(/Claude Haiku presets cover inputs up to 100k tokens/)).toBeVisible();
    await expect(page.getByText(/OpenAI presets cover inputs up to 272K tokens/)).toBeVisible();
    await preset.selectOption("GPT-6.2 Sol");
    await expect(page.getByLabel("Provider", { exact: true })).toHaveValue("openai");
    await expect(page.getByLabel("Exact model identifier")).toHaveValue("gpt-6.2-sol");
    await expect(page.getByLabel("Input $ / million tokens", { exact: true })).toHaveValue("2");
    await expect(page.getByLabel("Output $ / million tokens")).toHaveValue("10");
    await expect(page.getByLabel("Cache read $ / million tokens")).toHaveValue("0.1");
    await expect(page.getByLabel("Cache write $ / million tokens")).toHaveValue("2.5");
    await expect(page.getByLabel("Price verified on")).toHaveValue("2026-11-22");
    await expect(page.getByLabel("Additional model settings (JSON)")).toHaveValue('{"reasoning_effort":"medium"}');
    await page.getByRole("button", { name: "Save model", exact: true }).click();
    await expect(page.getByText("Model configuration saved.", { exact: true })).toBeVisible();

    await page.getByRole("button", { name: "Runs", exact: true }).click();
    const picker = page.getByLabel("Model", { exact: true });
    await picker.selectOption("model:openai:gpt-6.2-sol");
    await expect(picker.locator("option:checked")).toHaveText("GPT-6.2 Sol · OpenAI");
    const effort = page.getByLabel("Reasoning effort", { exact: true });
    await expect(effort).toHaveValue("medium");
    await expect(effort.locator("option")).toHaveText(["Low", "Medium", "High", "Extra high", "Max"]);
    await expect(page.getByText(/Configure a supported model/)).toHaveCount(0);
    await expect(page.getByRole("button", { name: /Start test episode/ })).toBeEnabled();
    expect(launches).toHaveLength(0);
  } finally {
    const response = await page.request.put("/api/settings", {
      headers, data: { models: original.models, budgets: original.budgets, skills: original.skills },
    });
    expect(response.ok()).toBe(true);
  }
});

const EMPTY_STATE = "No provider model is configured.";
const DRAFT = { deck: "BLUE", stake: "PURPLE", seed: "draft-seed" };

// Runs a check on a phone-sized screen with no provider model configured, then restores the
// original settings. Any launch is refused and recorded.
async function withoutModels(page: Page, check: (presets: Record<string, ModelConfig>, launches: unknown[]) => Promise<void>) {
  await page.setViewportSize({ width: 390, height: 844 });
  const bootstrap = await (await page.request.get("/api/bootstrap")).json();
  await awaitIdleWorker(page, bootstrap.operator_token);
  const headers = { "X-BH-Operator": bootstrap.operator_token };
  const original = bootstrap.config;
  const put = async (models: Record<string, ModelConfig>) => {
    const response = await page.request.put("/api/settings", {
      headers, data: { models, budgets: original.budgets, skills: original.skills },
    });
    expect(response.ok()).toBe(true);
  };
  const launches: unknown[] = [];
  await page.route("**/api/runs", async (route) => {
    launches.push(route.request().postDataJSON());
    await route.fulfill({ status: 409, json: { detail: "UNEXPECTED_RUN" } });
  });
  try {
    await put({});
    await page.goto("/");
    await check(original.model_presets, launches);
  } finally {
    await put(original.models);
  }
}

async function enterDraft(page: Page) {
  await page.getByLabel("Deck", { exact: true }).selectOption(DRAFT.deck);
  await page.getByLabel("Stake (difficulty)").selectOption(DRAFT.stake);
  await page.getByLabel("Private seed").fill(DRAFT.seed);
}

// How far a tab sticks out of the tab row's visible box, measured as navigation-ux.spec.ts does.
function overhang(tab: Locator) {
  return tab.evaluate((button) => {
    const row = button.closest("nav")!;
    const left = row.getBoundingClientRect().left + row.clientLeft;
    const { left: start, right: end } = button.getBoundingClientRect();
    return Math.max(0, left - start, end - (left + row.clientWidth));
  });
}

test("with no provider model, the run screen says so and still offers the baselines", async ({ page }) => {
  await withoutModels(page, async () => {
    await expect(page.getByText(EMPTY_STATE)).toBeVisible();
    const picker = page.getByLabel("Model", { exact: true });
    await expect(picker.locator("optgroup[label='Models']")).toHaveCount(0);
    // toBeEnabled() on an option inside a labelled select checks the select, so match :enabled.
    for (const baseline of ["heuristic", "random_legal"])
      await expect(picker.locator(`option[value='${baseline}']:enabled`)).toHaveCount(1);
  });
});

test("the empty state links to the model form, scrolled into view with Preset focused", async ({ page }) => {
  await withoutModels(page, async () => {
    await enterDraft(page);
    const link = page.getByRole("link", { name: "Add a model", exact: true });
    await expect(link).toBeVisible();
    await link.click();
    await expect(page).toHaveURL(/#models\/connection$/);
    await expect(page.getByRole("heading", { name: "Model connection & pricing" })).toBeInViewport();
    await expect(page.getByLabel("Preset", { exact: true })).toBeFocused();
  });
});

test("that link shows the whole Models & budgets tab in the phone tab row", async ({ page }) => {
  await withoutModels(page, async () => {
    await enterDraft(page);
    const link = page.getByRole("link", { name: "Add a model", exact: true });
    await expect(link).toBeVisible();
    await link.click();
    await expect(page).toHaveURL(/#models\/connection$/);
    const tab = page.getByRole("navigation").getByRole("button", { name: "Models & budgets", exact: true });
    await expect(tab).toBeAttached();
    await expect(tab).toHaveClass(/\bactive\b/);
    await expect.poll(() => overhang(tab)).toBeLessThan(1);
  });
});

test("a preset saved through that link replaces the empty state and keeps the launch draft", async ({ page }) => {
  await withoutModels(page, async (presets, launches) => {
    const [name, preset] = Object.entries(presets)[0];
    const emptyState = page.getByText(EMPTY_STATE);
    await expect(emptyState).toBeVisible();
    await enterDraft(page);
    const link = page.getByRole("link", { name: "Add a model", exact: true });
    await expect(link).toBeVisible();
    await link.click();
    await page.getByLabel("Preset", { exact: true }).selectOption(name);
    await expect(page.getByLabel("Input $ / million tokens", { exact: true })).toHaveValue(String(preset.input_usd_per_million));
    await expect(page.getByLabel("Price verified on")).toHaveValue(preset.pricing_date);
    await page.getByRole("button", { name: "Save model", exact: true }).click();
    await expect(page.getByText("Model configuration saved.", { exact: true })).toBeVisible();

    await page.getByRole("button", { name: "Runs", exact: true }).click();
    const picker = page.getByLabel("Model", { exact: true });
    await expect(picker.locator("optgroup[label='Models'] option")).toHaveText([`${name} · ${providerName(preset.provider)}`]);
    await expect(emptyState).toHaveCount(0);
    await expect(page.getByLabel("Deck", { exact: true })).toHaveValue(DRAFT.deck);
    await expect(page.getByLabel("Stake (difficulty)")).toHaveValue(DRAFT.stake);
    await expect(page.getByLabel("Private seed")).toHaveValue(DRAFT.seed);
    await expect(picker).toHaveValue("heuristic");
    expect(launches).toHaveLength(0);
  });
});
