import { test, expect, type Locator, type Page } from "@playwright/test";
import { explorerEpisode, mockExplorer } from "./explorerFixture";

test("empty destinations explain how to choose a run and participate in browser history", async ({ page }) => {
  await mockExplorer(page);
  await page.goto("/");
  await page.getByRole("button", { name: "Decision explorer", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Choose a run to explore" })).toBeVisible();
  await expect(page).toHaveURL(/#explore$/);
  await page.getByRole("button", { name: "Open run library" }).click();
  await expect(page.getByRole("heading", { name: "Runs and experiments" })).toBeVisible();
  await page.goBack();
  await expect(page.getByRole("heading", { name: "Choose a run to explore" })).toBeVisible();
  await page.getByRole("button", { name: "Horizon review", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Choose a run for staged review" })).toBeVisible();
});

test("replacing an inspected run through a URL cannot discard an assessment silently", async ({ page }) => {
  await mockExplorer(page);
  await page.goto(`/#explore/${explorerEpisode}/20`);
  await page.getByRole("button", { name: "Annotate this decision" }).click();
  await page.getByLabel("What tradeoff do you see?").fill("Keep this reasoning draft.");
  page.once("dialog", (dialog) => { void dialog.dismiss(); });
  await page.evaluate(() => { window.location.hash = `#explore/${"f".repeat(32)}/0`; });
  await expect(page).toHaveURL(new RegExp(`#explore/${explorerEpisode}/20$`));
  await expect(page.getByLabel("What tradeoff do you see?")).toHaveValue("Keep this reasoning draft.");
  await page.getByRole("button", { name: "Models & budgets", exact: true }).click();
  await page.getByRole("button", { name: "Decision explorer", exact: true }).click();
  await expect(page.getByLabel("What tradeoff do you see?")).toHaveValue("Keep this reasoning draft.");
});

const PHONE = { width: 390, height: 844 };
const tabButton = (page: Page, name: string) => page.getByRole("navigation").getByRole("button", { name, exact: true });

// How far a tab sticks out of the tab row's visible box: the row's rect less its borders and any
// scrollbar. Rects are fractional while the row's widths are whole pixels, so under a pixel is in view.
function overhang(tab: Locator) {
  return tab.evaluate((button) => {
    const row = button.closest("nav")!;
    const left = row.getBoundingClientRect().left + row.clientLeft;
    const { left: start, right: end } = button.getBoundingClientRect();
    return Math.max(0, left - start, end - (left + row.clientWidth));
  });
}

for (const [hash, name] of [["#models/connection", "Models & budgets"], ["#cloud", "Cloud Workers"]]) {
  test(`a direct load of ${hash} on a phone shows the whole ${name} tab`, async ({ page }) => {
    await page.setViewportSize(PHONE);
    await page.goto(`/${hash}`);
    const tab = tabButton(page, name);
    await expect(tab).toBeAttached();
    await expect(tab).toHaveClass(/\bactive\b/);
    await expect.poll(() => overhang(tab)).toBeLessThan(1);
  });
}

test("a click on a tab past the phone tab row's edge shows the whole tab", async ({ page }) => {
  await page.setViewportSize(PHONE);
  await page.goto("/");
  const runs = tabButton(page, "Runs");
  await expect(runs).toBeAttached();
  // Chosen by measuring, so the runner's fonts do not decide which tab it is.
  const name = await runs.evaluate((first) => {
    const row = first.closest("nav")!;
    const right = row.getBoundingClientRect().left + row.clientLeft + row.clientWidth;
    return Array.from(row.querySelectorAll("button")).find((button) => button.getBoundingClientRect().right - right >= 1)?.textContent;
  });
  expect(name, "a tab reaches past the tab row's right edge").toBeTruthy();
  const tab = tabButton(page, name!);
  await expect(tab).toBeAttached();
  // Playwright's click scrolls its target into view first, which would hide the fault; this does not.
  await tab.dispatchEvent("click");
  await expect(tab).toHaveClass(/\bactive\b/);
  await expect.poll(() => overhang(tab), { message: `the clicked ${name} tab lies inside the tab row` }).toBeLessThan(1);
});

test("switching tabs through the URL on a phone puts the page back where it was", async ({ page }) => {
  await page.setViewportSize(PHONE);
  await page.goto("/");
  const heading = page.getByRole("heading", { name: "Runs and experiments" });
  await expect(heading).toBeVisible();
  // Loading puts the Runs tab's position back a frame after its route applies, so scroll until it holds.
  const saved = 400;
  await expect.poll(() => page.evaluate((y) => new Promise((resolve) => {
    window.scrollTo(0, y);
    requestAnimationFrame(() => resolve(window.scrollY));
  }), saved)).toBe(saved);
  // Through the URL, not a click: a click first scrolls the page up to the tab row.
  await page.evaluate(() => { window.location.hash = "#cloud"; });
  await expect(page.getByRole("heading", { name: "Cloud Workers", level: 1 })).toBeVisible();
  await page.evaluate(() => { window.location.hash = "#runs"; });
  await expect(heading).toBeVisible();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(saved);
});

for (const viewport of [PHONE, { width: 1280, height: 900 }]) {
  test(`the model form's save button stands clear of the heading below it at ${viewport.width} px`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await page.goto("/#models/connection");
    const save = page.getByRole("button", { name: "Save model", exact: true });
    const heading = page.getByRole("heading", { name: "Configured models", exact: true });
    await expect(save).toBeVisible();
    await expect(heading).toBeVisible();
    // Both edges are read from one layout, so the form's scroll into view cannot skew the gap.
    const gap = await save.evaluate((button, below) => below.getBoundingClientRect().top - button.getBoundingClientRect().bottom, await heading.elementHandle());
    expect(gap, `Save model's bottom edge is ${gap} px above Configured models`).toBeGreaterThanOrEqual(12);
  });
}
