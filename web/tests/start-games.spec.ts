import { createHash, createVerify, generateKeyPairSync, randomBytes, type KeyObject } from "node:crypto";
import { expect, test, type Page } from "@playwright/test";

// The server's routes are mocked; the owner's passkey is Chromium's virtual authenticator,
// holding a key made for each test.

type Preset = { name: string; agent: string; paid: boolean; per_game_cap_usd: number | null };
type Json = Record<string, any>;
type Answer = { status: number; json: Json };

const hex = (bytes = 16) => randomBytes(bytes).toString("hex");
const sha256 = (text: string) => createHash("sha256").update(text).digest("hex");
const exact = (value: number) => Math.round(value * 1e6) / 1e6;
const LEDGER = hex();
const BASELINE: Preset = { name: "baseline", agent: "heuristic", paid: false, per_game_cap_usd: null };
const PAID: Preset = { name: "luna", agent: "luna6", paid: true, per_game_cap_usd: 0.3 };
const STORED = "cloud-launch-request";
const SPEND_LINE = "Estimate, not a cap: a Droplet bills until it's deleted, and a game's deadline doesn't delete it.";
const FALLBACK = "The controller refused it; the code names why.";
const BOOTSTRAP = {
  operator_token: "mock", config: { workbench: false, models: {}, model_capabilities: {}, budgets: {} },
  workbench: false, view_only: true, cloud_launch: true, paid_credentials: {},
};
const STATUS = {
  read_at: "2026-12-06T18:30:05+00:00", ledger: { id: LEDGER, state: "IDENTIFIED" }, launches: "ALLOWED", refusals: [], alerts: [],
  inventory: null, budget_usd: { total: 10, remaining: 9.5, worst_case_per_run: 0.144 }, runs: [],
};

function terms(preset: Preset, count: number, requestId: string, hourly: number) {
  const perGame = exact(hourly * 4);
  return {
    count, stake: "GOLD", run_ids: Array.from({ length: count }, (_, index) => `d${requestId.slice(0, 12)}-${index + 1}`), preset,
    infrastructure: {
      region: "nyc3", size: "s-2vcpu-4gb", hourly_price_usd: hourly, max_run_hours: 4, max_worker_hours: 4,
      per_game_usd: perGame, batch_usd: exact(perGame * count), remaining_after_usd: exact(9.5 - perGame * count),
    },
    model: preset.per_game_cap_usd === null ? null : { agent: preset.agent, per_game_cap_usd: preset.per_game_cap_usd, batch_cap_usd: exact(preset.per_game_cap_usd * count) },
  };
}

function view(requestId: string, changes: Json = {}): Json {
  return {
    request_id: requestId, state: "preparing", final: false, code: null, reasons: [], reconciliation_needed: false, create_cleanup_verified: false, notes: [],
    terms: null, plan_code: null, expires_at: null, options: null, runs: [], ...changes,
  };
}

/** The dashboard's launch routes, and the launcher behind them, which issues the terms of a
 * filed request the next time the browser looks, unless `answering` is off. */
class Server {
  presets = [BASELINE, PAID];
  refused: Record<number, { refusals: string[]; shortfall_usd: number }> = {};
  // The worker setting: the counts offered, and the largest a preview accepts.
  slots = 4;
  previews: (number | null)[] = [];
  hourly = 0.036;
  answering = true;
  starts: Json[] = [];
  confirms: Json[] = [];
  views = new Map<string, Json>();
  challenge = randomBytes(32).toString("base64url");
  credentialId = "";
  startAnswer?: (body: Json) => Answer;
  confirmAnswer?: (body: Json) => Answer;

  preview(name: string | null, count: number | null) {
    const request_id = hex();
    const preset = this.presets.find((item) => item.name === name);
    const shown = preset && count !== null ? terms(preset, count, request_id, this.hourly) : null;
    return {
      request_id, ledger: { id: LEDGER, state: "IDENTIFIED" }, owner_enrolled: true, slots: this.slots, presets: this.presets,
      preset: preset ? name : null, count: preset ? count : null,
      counts: preset ? Array.from({ length: this.slots }, (_, index) => index + 1).map((size) => ({ count: size, refusals: this.refused[size]?.refusals ?? [], shortfall_usd: this.refused[size]?.shortfall_usd ?? 0 })) : [],
      terms: shown, refusals: shown && count !== null ? this.refused[count]?.refusals ?? [] : [],
      preview_hash: shown ? sha256(JSON.stringify(shown)) : null,
    };
  }

  issued(body: Json): Json {
    const preset = this.presets.find((item) => item.name === body.preset)!;
    const signed = terms(preset, body.count, body.request_id, this.hourly);
    return view(body.request_id, {
      state: "issued",
      terms: {
        ...signed, stake: body.stake, model: signed.model && { ...signed.model, model: "fixture-model" },
        harness: { commit: sha256("commit").slice(0, 40), native_fingerprint: sha256("native") },
        bundle: { name: "balatro-linux", sha256: sha256("bundle") }, certificate: { generation: "first", sha256: sha256("certificate") },
      },
      plan_code: sha256(body.request_id).slice(0, 8), expires_at: new Date(Date.now() + 300_000).toISOString(),
      options: { challenge: this.challenge, rpId: "localhost", allowCredentials: [{ type: "public-key", id: this.credentialId }], userVerification: "required", timeout: 10_000 },
    });
  }

  change(requestId: string, changes: Json) {
    this.views.set(requestId, { ...this.views.get(requestId), ...changes });
  }

  async serve(page: Page) {
    await page.route("**/api/**", async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname;
      const read = /^\/api\/cloud\/launch\/requests\/([0-9a-f]{32})$/.exec(path);
      if (path === "/api/bootstrap") return route.fulfill({ json: BOOTSTRAP });
      if (path === "/api/cloud/status") return route.fulfill({ json: STATUS });
      if (["/api/episodes", "/api/panels", "/api/batches"].includes(path)) return route.fulfill({ json: [] });
      if (path === "/api/operator/status") return route.fulfill({ json: { running: false, active_episode: null, episodes: [], error: null } });
      if (path === "/api/cloud/launch/preview") {
        const text = url.searchParams.get("count");
        const count = text === null ? null : Number(text);
        this.previews.push(count);
        if (count !== null && count > this.slots) return route.fulfill({ status: 400, json: { error: "CLOUD_LAUNCH_COUNT_INVALID" } });
        const preview = this.preview(url.searchParams.get("preset"), count);
        if (preview.terms) preview.terms.stake = url.searchParams.get("stake") ?? "GOLD";
        return route.fulfill({ json: preview });
      }
      if (path === "/api/cloud/launch/start") {
        const body = request.postDataJSON();
        this.starts.push(body);
        const answer = this.startAnswer?.(body);
        if (answer) return route.fulfill(answer);
        this.views.set(body.request_id, view(body.request_id));
        return route.fulfill({ status: 202, json: this.views.get(body.request_id) });
      }
      if (read) {
        const found = this.views.get(read[1]);
        if (!found) return route.fulfill({ status: 404, json: { error: "CLOUD_LAUNCH_REQUEST_UNKNOWN" } });
        const body = this.starts.find((item) => item.request_id === read[1]);
        if (found.state === "preparing" && this.answering && body) this.views.set(read[1], this.issued(body));
        return route.fulfill({ json: this.views.get(read[1]) });
      }
      if (path === "/api/cloud/launch/confirm") {
        const body = request.postDataJSON();
        this.confirms.push(body);
        const answer = this.confirmAnswer?.(body);
        if (answer) return route.fulfill(answer);
        this.change(body.request_id, { state: "confirming", options: null });
        return route.fulfill({ status: 202, json: this.views.get(body.request_id) });
      }
      return route.fulfill({ json: {} });
    });
  }
}

/** The owner's passkey: a platform authenticator that verifies the user, or, with `verified`
 * off, one whose user verification fails, as a dismissed or failed Face ID does. */
async function passkey(page: Page, server: Server, verified = true) {
  const session = await page.context().newCDPSession(page);
  await session.send("WebAuthn.enable");
  const { authenticatorId } = await session.send("WebAuthn.addVirtualAuthenticator", {
    options: { protocol: "ctap2", transport: "internal", hasResidentKey: true, hasUserVerification: true, isUserVerified: verified, automaticPresenceSimulation: true },
  });
  const id = randomBytes(16);
  const { privateKey, publicKey } = generateKeyPairSync("ec", { namedCurve: "P-256" });
  await session.send("WebAuthn.addCredential", {
    authenticatorId,
    credential: { credentialId: id.toString("base64"), isResidentCredential: false, rpId: "localhost", privateKey: privateKey.export({ type: "pkcs8", format: "der" }).toString("base64"), signCount: 0 },
  });
  server.credentialId = id.toString("base64url");
  return { verify: (on: boolean) => session.send("WebAuthn.setUserVerified", { authenticatorId, isUserVerified: on }), publicKey };
}

/** The passkey signed this request's challenge, for this page's origin, with the user verified. */
function expectSigned(assertion: Json, server: Server, publicKey: KeyObject, origin: string) {
  const client = Buffer.from(assertion.response.clientDataJSON, "base64url");
  const data = Buffer.from(assertion.response.authenticatorData, "base64url");
  expect([assertion.id, assertion.rawId, assertion.type]).toEqual([server.credentialId, server.credentialId, "public-key"]);
  expect(JSON.parse(client.toString())).toMatchObject({ type: "webauthn.get", challenge: server.challenge, origin });
  expect(data[32] & 0x05).toBe(0x05);
  const signed = Buffer.concat([data, createHash("sha256").update(client).digest()]);
  expect(createVerify("SHA256").update(signed).verify(publicKey, Buffer.from(assertion.response.signature, "base64url"))).toBe(true);
}

async function open(page: Page, server: Server) {
  await server.serve(page);
  await page.goto("/#cloud");
  return page.getByRole("region", { name: "Start games" });
}

async function stored(page: Page, server: Server, changes: Json) {
  const requestId = hex();
  server.views.set(requestId, view(requestId, changes));
  await page.addInitScript(([key, value]) => sessionStorage.setItem(key, value),
    [STORED, JSON.stringify({ request_id: requestId, preset: "baseline", count: 1, preview_hash: sha256(requestId) })]);
  return open(page, server);
}

test("counts the controller refuses are disabled with their reasons, and nothing is chosen for the owner", async ({ page }) => {
  const server = new Server();
  server.refused = { 4: { refusals: ["INFRASTRUCTURE_BUDGET"], shortfall_usd: 0.05 } };
  const panel = await open(page, server);
  const presets = panel.getByRole("radio");
  await expect(presets).toHaveCount(2);
  for (const preset of await presets.all()) await expect(preset).not.toBeChecked();
  await expect(panel.getByText("Choose a preset.")).toBeVisible();
  await expect(panel.getByRole("button", { name: /^Start / })).toHaveCount(0);
  await panel.getByRole("radio", { name: /^baseline/ }).check();
  const counts = panel.getByRole("group", { name: "Number of games" });
  await expect(counts.getByRole("button", { name: "1", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(counts.getByRole("button", { name: "4", exact: true })).toBeDisabled();
  const refused = panel.getByRole("list", { name: "Counts that can't launch now" });
  await expect(refused).toContainText("4 games");
  await expect(refused).toContainText("This run’s infrastructure budget can’t cover that many workers.");
  await expect(refused).toContainText("INFRASTRUCTURE_BUDGET");
  await expect(refused).toContainText("Short by $0.05.");
  await expect(panel.getByRole("button", { name: "Start 1 game" })).toBeEnabled();
  await counts.getByRole("button", { name: "3", exact: true }).click();
  await expect(panel.getByRole("button", { name: "Start 3 games" })).toBeEnabled();
  await expect(panel.getByRole("region", { name: "Infrastructure" })).toContainText("$0.432");
  await expect(panel.getByRole("region", { name: "Model spend" })).toContainText("None: this preset makes no model calls.");
  await expect(panel).toContainText("Only the launcher checks the provider preflight");
  expect(server.starts).toEqual([]);
});

test("a lowered worker limit drops the chosen count's terms and asks for a new choice", async ({ page }) => {
  const limit = "The worker limit changed, so that count isn't offered now. Choose how many games to start.";
  const server = new Server();
  server.presets = [BASELINE];
  const panel = await open(page, server);
  const counts = panel.getByRole("group", { name: "Number of games" });
  await counts.getByRole("button", { name: "3", exact: true }).click();
  await expect(panel.getByRole("button", { name: "Start 3 games" })).toBeEnabled();
  await expect(panel.getByRole("region", { name: "Infrastructure" })).toContainText("$0.432");
  const lowered = server.previews.length;
  server.slots = 2;
  // The next poll is refused for count 3: its terms go, and no count is chosen for the owner.
  await expect(panel.getByText(limit)).toBeVisible({ timeout: 10000 });
  await expect(counts.getByRole("button")).toHaveText(["1", "2"]);
  await expect(counts.locator("[aria-pressed=true]")).toHaveCount(0);
  await expect(panel.getByRole("region", { name: "Infrastructure" })).toHaveCount(0);
  await expect(panel.getByRole("button", { name: "Choose how many games" })).toBeDisabled();
  await expect(panel.getByRole("button", { name: /^Start / })).toHaveCount(0);
  await expect(panel.getByRole("alert")).toHaveCount(0);
  const asked = server.previews.slice(lowered);
  expect(asked).toContain(null);
  expect(asked.every((count) => count === 3 || count === null)).toBe(true);
  // An explicit choice reads its own terms, and the notice goes.
  await counts.getByRole("button", { name: "2", exact: true }).click();
  await expect(panel.getByRole("button", { name: "Start 2 games" })).toBeEnabled();
  await expect(panel.getByRole("region", { name: "Infrastructure" })).toContainText("$0.288");
  await expect(panel.getByText(limit)).toHaveCount(0);
  expect(server.starts).toEqual([]);
});

test("a lowered worker limit leaves a request already filed as it was", async ({ page }) => {
  const server = new Server();
  server.presets = [BASELINE];
  const panel = await open(page, server);
  await panel.getByRole("group", { name: "Number of games" }).getByRole("button", { name: "2", exact: true }).click();
  await panel.getByRole("button", { name: "Start 2 games" }).click();
  const card = panel.getByRole("region", { name: "Confirmation card" });
  const requestId = server.starts[0].request_id;
  await expect(card).toContainText(`2 games · Gold Stake · plan ${sha256(requestId).slice(0, 8)}`);
  server.slots = 1;
  // Longer than a preview poll and several request polls.
  await page.waitForTimeout(6000);
  await expect(panel.getByText("Check the terms on the card, then confirm with your passkey.")).toBeVisible();
  await expect(card).toContainText(`2 games · Gold Stake · plan ${sha256(requestId).slice(0, 8)}`);
  await expect(panel).not.toContainText("The worker limit changed");
  expect(server.starts).toHaveLength(1);
  expect(await page.evaluate((key) => JSON.parse(sessionStorage.getItem(key) ?? "null")?.count, STORED)).toBe(2);
});

test("the card shows what the passkey signs, and a double tap starts once and confirms once", async ({ page }) => {
  const server = new Server();
  server.presets = [PAID];
  const key = await passkey(page, server);
  const panel = await open(page, server);
  await expect(panel.getByRole("radio", { name: /^luna/ })).toBeChecked();
  await expect(panel.getByLabel("Stake (difficulty)")).toHaveValue("GOLD");
  await panel.getByLabel("Stake (difficulty)").selectOption("RED");
  await panel.getByRole("group", { name: "Number of games" }).getByRole("button", { name: "3", exact: true }).click();
  await panel.getByRole("button", { name: "Start 3 games" }).dblclick();
  const card = panel.getByRole("region", { name: "Confirmation card" });
  await expect(card).toBeVisible();
  expect(server.starts).toHaveLength(1);
  const requestId = server.starts[0].request_id;
  expect(server.starts[0].stake).toBe("RED");
  await expect(card).toContainText(`3 games · Red Stake · plan ${sha256(requestId).slice(0, 8)}`);
  await expect(card).toContainText([1, 2, 3].map((index) => `d${requestId.slice(0, 12)}-${index}`).join(" "));
  const infrastructure = card.getByRole("region", { name: "Infrastructure" });
  await expect(infrastructure).toContainText(/Worker hours\s*4/);
  await expect(infrastructure).toContainText(/Reserved per worker\s*\$0\.144/);
  await expect(infrastructure).toContainText(/Reserved for the batch\s*\$0\.432/);
  await expect(infrastructure).toContainText(SPEND_LINE);
  const model = card.getByRole("region", { name: "Model spend" });
  await expect(model).toContainText(/Cap per game\s*\$0\.30/);
  await expect(model).toContainText(/Cap for the batch\s*\$0\.90/);
  await expect(card).toContainText("fixture-model");
  const confirm = card.getByRole("button", { name: "Confirm with your passkey" });
  await confirm.dblclick();
  await expect(panel.getByText("Confirmed. Waiting for the launcher to take the request; nothing has started yet.")).toBeVisible();
  expect(server.confirms).toHaveLength(1);
  expect(server.confirms[0].request_id).toBe(requestId);
  expectSigned(server.confirms[0].assertion, server, key.publicKey, new URL(page.url()).origin);
});

test("a dismissed passkey prompt files nothing, and the owner can confirm again until the expiry", async ({ page }) => {
  const server = new Server();
  server.presets = [BASELINE];
  const key = await passkey(page, server, false);
  const panel = await open(page, server);
  await panel.getByRole("button", { name: "Start 1 game" }).click();
  const card = panel.getByRole("region", { name: "Confirmation card" });
  await card.getByRole("button", { name: "Confirm with your passkey" }).click();
  await expect(card.getByRole("alert")).toContainText("Nothing started. The passkey prompt was dismissed or couldn't verify you", { timeout: 20000 });
  expect(server.confirms).toEqual([]);
  await key.verify(true);
  await card.getByRole("button", { name: "Confirm with your passkey" }).click();
  await expect(panel.getByText(/^Confirmed\./)).toBeVisible();
  expect(server.confirms).toHaveLength(1);
});

test("a passkey answer the server refuses names the failed check in plain words", async ({ page }) => {
  const server = new Server();
  server.presets = [BASELINE];
  server.confirmAnswer = () => ({ status: 403, json: { error: "OWNER_CONFIRMATION_INVALID", check: "user_verified" } });
  await passkey(page, server);
  const panel = await open(page, server);
  await panel.getByRole("button", { name: "Start 1 game" }).click();
  const card = panel.getByRole("region", { name: "Confirmation card" });
  await card.getByRole("button", { name: "Confirm with your passkey" }).click();
  await expect(card.getByRole("alert")).toContainText("the device didn't verify you with Face ID or its passcode. Nothing started.");
  await expect(card.getByRole("alert")).toContainText("OWNER_CONFIRMATION_INVALID");
  await expect(card.getByRole("button", { name: "Confirm with your passkey" })).toBeEnabled();
});

test("an expired confirmation drops the card for a new preview that needs a new start", async ({ page }) => {
  const server = new Server();
  server.presets = [BASELINE];
  const panel = await open(page, server);
  await panel.getByRole("button", { name: "Start 1 game" }).click();
  const card = panel.getByRole("region", { name: "Confirmation card" });
  await expect(card).toBeVisible();
  server.change(server.starts[0].request_id, { state: "expired", final: true, options: null });
  await expect(card).toHaveCount(0, { timeout: 10000 });
  await expect(panel.getByText(/^The confirmation expired, so nothing started\./)).toBeVisible();
  await expect(panel.getByRole("button", { name: "Start 1 game" })).toBeEnabled();
  expect([server.starts.length, server.confirms.length]).toEqual([1, 0]);
});

test("a term changed before the start or before the take shows a new preview", async ({ page }) => {
  const server = new Server();
  server.presets = [BASELINE];
  await passkey(page, server);
  server.startAnswer = (body) => {
    server.startAnswer = undefined;
    server.hourly = 0.05;
    return { status: 409, json: { error: "CLOUD_LAUNCH_PLAN_CHANGED", preview: server.preview(body.preset, body.count) } };
  };
  const panel = await open(page, server);
  await expect(panel.getByRole("region", { name: "Infrastructure" })).toContainText("$0.144");
  await panel.getByRole("button", { name: "Start 1 game" }).click();
  await expect(panel.getByText(/^The terms changed, so nothing started on the old ones\./)).toBeVisible();
  await expect(panel.getByRole("region", { name: "Infrastructure" })).toContainText(/Reserved per worker\s*\$0\.20/);
  await panel.getByRole("button", { name: "Start 1 game" }).click();
  const card = panel.getByRole("region", { name: "Confirmation card" });
  await card.getByRole("button", { name: "Confirm with your passkey" }).click();
  await expect(panel.getByText(/^Confirmed\./)).toBeVisible();
  server.change(server.starts[1].request_id, { state: "refused", final: true, code: "CLOUD_LAUNCH_PLAN_CHANGED", reasons: ["CLOUD_LAUNCH_PLAN_CHANGED"] });
  await expect(card).toHaveCount(0, { timeout: 10000 });
  await expect(panel.getByText(/^The terms changed, so nothing started on the old ones\./)).toBeVisible();
  await expect(panel.getByRole("button", { name: "Start 1 game" })).toBeEnabled();
});

test("the request is kept through a refresh, and a launcher that hasn't answered is said plainly", async ({ page }) => {
  const server = new Server();
  server.presets = [BASELINE];
  server.answering = false;
  const panel = await open(page, server);
  await panel.getByRole("button", { name: "Start 1 game" }).click();
  await expect(panel.getByText("Waiting for the launcher's exact terms. It hasn't answered yet, and nothing has started.")).toBeVisible();
  await page.reload();
  await expect(panel.getByText("Waiting for the launcher's exact terms. It hasn't answered yet, and nothing has started.")).toBeVisible();
  server.answering = true;
  const card = panel.getByRole("region", { name: "Confirmation card" });
  await expect(card).toContainText(`plan ${sha256(server.starts[0].request_id).slice(0, 8)}`, { timeout: 10000 });
  await page.reload();
  await expect(card).toContainText(`plan ${sha256(server.starts[0].request_id).slice(0, 8)}`);
  expect(server.starts).toHaveLength(1);
});

test("a batch left running with provider calls off is said to need an operator", async ({ page }) => {
  const server = new Server();
  const panel = await stored(page, server, {
    state: "taken", reconciliation_needed: true,
    runs: [{ run_id: "d0123456789ab-1", outcome: "launched", state: "running", reasons: [] }],
  });
  const alert = panel.getByRole("alert");
  await expect(alert).toContainText("A batch was left running while provider calls are off. An operator must reconcile it from the command line before anything else starts.");
  await expect(alert).toContainText("CLOUD_LAUNCH_RECONCILIATION_NEEDED");
  await expect(panel.getByRole("list", { name: "Run outcomes" })).toContainText("launched · running");
  await expect(panel.getByRole("button", { name: "Start again" })).toHaveCount(0);
});

test("a batch refused while a worker's cleanup is unverified is followed until it is, then says so and can start again", async ({ page }) => {
  const unknown = "A create may have made a Droplet that nobody has found yet.";
  const verified = "The create's outcome was unknown at first. Its cleanup has since been verified.";
  const server = new Server();
  // Two games: the first create's outcome unknown, so the second run was stopped by it.
  const unresolved = { run_id: "d0123456789ab-1", outcome: "create_unresolved", state: "create_unresolved", reasons: [] };
  const stopped = { run_id: "d0123456789ab-2", outcome: "refused", state: null, reasons: ["CREATE_UNRESOLVED"] };
  const panel = await stored(page, server, {
    state: "refused", reconciliation_needed: true, create_cleanup_verified: false, code: "CREATE_UNRESOLVED", reasons: ["CREATE_UNRESOLVED"], runs: [unresolved, stopped],
  });
  const reasons = panel.getByRole("list", { name: "Why it was refused" });
  const runs = panel.getByRole("list", { name: "Run outcomes" }).getByRole("listitem");
  await expect(panel.getByText("Refused: no game started. A worker may still exist until its cleanup is verified.")).toBeVisible();
  await expect(panel.getByRole("alert")).toContainText("A batch was left running while provider calls are off. An operator must reconcile it from the command line before anything else starts.");
  await expect(reasons).toContainText(unknown);
  await expect(runs.nth(1)).toContainText(unknown);
  await expect(panel.getByRole("button", { name: "Start again" })).toHaveCount(0);
  // The next poll finds the request final, and the create it held as unresolved torn down.
  const [requestId] = server.views.keys();
  server.change(requestId, { final: true, reconciliation_needed: false, create_cleanup_verified: true, runs: [{ ...unresolved, state: "torn_down" }, stopped] });
  await expect(panel.getByRole("button", { name: "Start again" })).toBeVisible({ timeout: 10000 });
  await expect(panel.getByText("Refused: nothing was launched.")).toBeVisible();
  await expect(panel.getByRole("alert")).toHaveCount(0);
  await expect(reasons).toContainText(verified);
  await expect(runs.nth(0)).toContainText("create unresolved · torn_down");
  await expect(runs.nth(1)).toContainText(verified);
  await expect(panel).not.toContainText(unknown);
});

test("a request refused at admission over another run's unknown create never says a cleanup was verified", async ({ page }) => {
  const server = new Server();
  server.presets = [BASELINE];
  // As the launcher leaves it: final, owning no run, with its reasons in the launcher's order.
  const panel = await stored(page, server, {
    state: "refused", final: true, code: "CLOUD_LAUNCH_PLAN_CHANGED", reasons: ["CLOUD_LAUNCH_PLAN_CHANGED", "CREATE_UNRESOLVED", "CONCURRENCY_LIMIT"],
    runs: [], reconciliation_needed: false, create_cleanup_verified: false,
  });
  // A changed plan leads, so the panel drops the request for a new preview.
  await expect(panel.getByText(/^The terms changed, so nothing started on the old ones\./)).toBeVisible({ timeout: 10000 });
  await expect(panel.getByRole("button", { name: "Start 1 game" })).toBeEnabled();
  await expect(panel.getByRole("list", { name: "Why it was refused" })).toHaveCount(0);
  await expect(panel).not.toContainText("Its cleanup has since been verified.");
  expect(await page.evaluate((key) => sessionStorage.getItem(key), STORED)).toBeNull();
});

test("a request made final without seeing its unknown create torn down keeps the present tense", async ({ page }) => {
  const unknown = "A create may have made a Droplet that nobody has found yet.";
  const server = new Server();
  // As finish() leaves a request whose run's ledger record was lost: final, though the row of
  // its unknown create never read torn down.
  const unresolved = { run_id: "d0123456789ab-1", outcome: "create_unresolved", state: "create_unresolved", reasons: [] };
  const stopped = { run_id: "d0123456789ab-2", outcome: "refused", state: null, reasons: ["CREATE_UNRESOLVED"] };
  const panel = await stored(page, server, {
    state: "refused", final: true, code: "CREATE_UNRESOLVED", reasons: ["CREATE_UNRESOLVED"],
    reconciliation_needed: false, create_cleanup_verified: false, runs: [unresolved, stopped],
  });
  await expect(panel.getByRole("list", { name: "Why it was refused" })).toContainText(unknown);
  await expect(panel.getByRole("list", { name: "Run outcomes" }).getByRole("listitem").nth(1)).toContainText(unknown);
  await expect(panel).not.toContainText("Its cleanup has since been verified.");
  await expect(panel.getByRole("button", { name: "Start again" })).toBeVisible();
});

// Every code a refused request or an answer can show, the first as a real record's first.
const CODES = [
  "CLOUD_LAUNCH_RECONCILIATION_NEEDED", "CLOUD_LAUNCH_BUSY", "CLOUD_LAUNCH_PLAN_CHANGED", "CLOUD_LAUNCH_EXPIRED", "CLOUD_LAUNCH_NOT_ISSUED",
  "CLOUD_LAUNCH_NOT_FILED", "CLOUD_LAUNCH_REQUEST_REUSED", "CLOUD_LAUNCH_REQUEST_UNKNOWN", "CLOUD_LAUNCH_PRESET_UNKNOWN",
  "CLOUD_LAUNCH_COUNT_INVALID", "CLOUD_LAUNCH_BODY_TOO_LARGE", "OWNER_NOT_ENROLLED", "OWNER_CONFIRMATION_INVALID", "CONTROLLER_BUSY",
  "CONTROLLER_IDENTITY_MISMATCH", "RUN_ID_EXISTS", "CLOUD_SETTINGS_INVALID", "CLOUD_LEDGER_UNREADABLE", "CLOUD_LEDGER_UNIDENTIFIED",
  "CLOUD_LEDGER_IDENTITY_MOVED", "MODEL_KEY_MISSING", "MODEL_SOCKET_PATH_TOO_LONG", "INFRASTRUCTURE_BUDGET", "CONCURRENCY_LIMIT",
  "CREATE_UNRESOLVED", "CLEANUP_UNVERIFIED", "UNMATCHED_DROPLET", "INVENTORY_UNVERIFIED", "RUN_OVERDUE", "HARNESS_TREE_DIRTY",
  "CERTIFICATE_NOT_SELECTED",
];

test("every refusal a request can end with is said in plain words", async ({ page }) => {
  const server = new Server();
  server.presets = [BASELINE];
  const panel = await stored(page, server, { state: "refused", final: true, code: CODES[0], reasons: CODES });
  await expect(panel.getByText("Refused: nothing was launched.")).toBeVisible();
  const reasons = panel.getByRole("list", { name: "Why it was refused" }).getByRole("listitem");
  await expect(reasons).toHaveCount(CODES.length);
  for (const [index, code] of CODES.entries()) {
    await expect(reasons.nth(index)).toContainText(code);
    await expect(reasons.nth(index)).not.toContainText(FALLBACK);
  }
  await panel.getByRole("button", { name: "Start again" }).click();
  await expect(panel.getByRole("button", { name: "Start 1 game" })).toBeVisible();
  expect(await page.evaluate((key) => sessionStorage.getItem(key), STORED)).toBeNull();
});

for (const width of [390, 1280]) {
  test(`Cloud Workers signs a mixed Claude and GPT queue and shows its history at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 880 });
    const server = new Server();
    await passkey(page, server);
    await server.serve(page);
    const agent = { preset: "sonnet", agent: "sonnet", model: "claude-sonnet-5-5", per_game_cap_usd: 1 };
    const luna = { preset: "luna", agent: "luna6", model: "gpt-6-luna", per_game_cap_usd: 1 };
    const variants = [{ ...agent, effort: "low" }, { ...agent, effort: "max" }, { ...luna, effort: "medium" }];
    const benchmarks = { infrastructure: { budget_usd: 0.4, per_worker_usd: 0.1, max_workers: 4 },
      queues: [{ name: "full", games: 40, max_model_cost_usd: 120, allow_run_cap: true },
      { name: "quick", games: 3, max_model_cost_usd: 30 }],
      agents: [{ ...agent, efforts: ["low", "medium", "high", "xhigh", "max"] },
        { ...luna, preset: "luna56", agent: "luna56", model: "gpt-5.6-luna", efforts: ["none"], tool_history: "calls" },
        { ...luna, efforts: ["medium"] }] };
    const selection = { ...terms(PAID, 120, hex(), 0.1), run_ids: [],
      benchmark: { workers: 3, games_per_agent: 40, variants, model_cap_usd: 120, model_reserve_usd: 120 } };
    function quote(benchmark: Json) {
      if (benchmark.cap_scope !== "run") return selection;
      const cap = Number(benchmark.model_cap);
      return { ...selection, benchmark: { ...selection.benchmark, cap_scope: "run",
        model_cap_usd: cap, model_reserve_usd: cap, minimum_cap_usd: 0.5 } };
    }
    await page.route("**/api/cloud/launch/preview*", (route) =>
      route.fulfill({ json: { ...server.preview(null, null), benchmarks } }));
    await page.route("**/api/cloud/launch/benchmark", (route) => {
      const { benchmark, stake } = route.request().postDataJSON();
      const cap = Number(benchmark.model_cap);
      const refused = benchmark.cap_scope === "run" ? cap < 0.5 || cap > 120 : cap < 120;
      return route.fulfill({ json: { request_id: hex(), preview_hash: hex(32), terms: { ...quote(benchmark), stake },
        refusals: refused ? ["BENCHMARK_MODEL_CAP"] : [] } });
    });
    await page.route("**/api/cloud/status", (route) => route.fulfill({ json: { ...STATUS, benchmarks: [{
      request_id: null, state: "complete", queue: "paired", created_at: STATUS.read_at, workers: 2, live: 0,
      model_pending: false, exposure_usd: 0,
      model_usd: 0.5, model_cap_usd: 1, infrastructure_usd: 0.04, variants,
      games: [{ number: 1, seed_number: 1, worker: 1, variant: 0, state: "ended", outcome: "WIN", scored: true, evidence: "native",
        actions: 12, last_progress_at: null, model_usd: 0.5, paid_calls: 8, started_at: STATUS.read_at, model_pending: false, import: "imported" }],
    }] } }));
    server.startAnswer = (body) => {
      const result = { ...server.issued({ ...body, preset: "luna" }), terms: { ...quote(body.benchmark), stake: body.stake } };
      server.views.set(body.request_id, result);
      return { status: 202, json: result };
    };
    await page.goto("/#cloud");
    await expect(page.getByText("1 won · 0 lost · 0 active · $0.50 on scored games")).toBeVisible();
    await expect(page.getByRole("link", { name: "View benchmark scores" })).toHaveAttribute("href", "#study");
    await page.getByText("Game records").click();
    await expect(page.getByRole("cell", { name: "WIN" })).toBeVisible();
    const picker = page.locator(".bench-picker");
    await expect(picker.getByRole("checkbox")).toHaveCount(0);
    const stake = picker.getByLabel("Stake (difficulty)");
    await expect(stake).toHaveValue("GOLD");
    await expect(stake.locator("option")).toHaveCount(8);
    await stake.selectOption("PURPLE");
    const row = (n: number) => picker.getByRole("group", { name: "Agent " + n });
    const workers = picker.getByRole("spinbutton", { name: "Workers" });
    const start = picker.getByRole("button", { name: "Start benchmark" });
    await expect(workers).toHaveValue("3");
    await picker.getByRole("button", { name: "Full 40 seeds" }).click();
    await expect(workers).toHaveValue("4");
    await picker.getByText(/Worker budget .* per run/).click();
    const budget = picker.getByLabel("Worker budget (USD)");
    await budget.fill("0.30");
    await expect(workers).toHaveValue("3");
    await budget.fill("0.299999");
    await expect(workers).toHaveValue("2");
    await budget.fill("0.09");
    await expect(workers).toHaveValue("0");
    await expect(start).toBeDisabled();
    await expect(picker.getByRole("alert")).toContainText("One worker needs $0.10");
    await budget.fill("0.41");
    await expect(start).toBeDisabled();
    await expect(picker.getByRole("alert")).toContainText("up to $0.40");
    await budget.fill("0.40");
    await expect(workers).toHaveValue("4");
    await workers.fill("2");
    await picker.getByRole("button", { name: "Auto · 4" }).click();
    await expect(workers).toHaveValue("4");
    await workers.fill("5");
    await expect(start).toBeDisabled();
    await expect(picker.getByRole("alert")).toContainText("Choose 1 to 4 workers");
    await workers.fill("4");
    await picker.getByRole("button", { name: "Fewer workers" }).click();
    await expect(row(1).getByLabel("Model")).toHaveValue("OpenAI Luna");
    await expect(row(1).getByLabel("Version")).toHaveValue("luna");
    await row(1).getByLabel("Version").selectOption("luna56");
    await expect(row(1).getByLabel("Reasoning")).toHaveValue("none");
    await expect(picker.getByText(/Encrypted reasoning/)).toBeVisible();
    await row(1).getByLabel("Model").selectOption("Claude Sonnet");
    await row(1).getByLabel("Reasoning").selectOption("low");
    const add = picker.getByRole("button", { name: "Add agent" });
    await add.click();
    await row(2).getByLabel("Model").selectOption("Claude Sonnet");
    await row(2).getByLabel("Reasoning").selectOption("low");
    await expect(picker.getByRole("alert")).toContainText("Each agent needs");
    await expect(start).toBeDisabled();
    await row(2).getByLabel("Reasoning").selectOption("max");
    await add.click();
    await expect(picker.getByText("120 games · 3 workers")).toBeVisible();
    await expect(start).toBeEnabled();
    await picker.locator(".bench-total summary").click();
    await picker.getByLabel("Model cap (USD)").fill("100");
    await expect(start).toBeDisabled();
    await expect(picker.getByRole("alert")).toContainText("Your cap is $100.00");
    await picker.getByLabel("Model cap (USD)").fill("");
    await picker.getByRole("button", { name: "Whole run" }).click();
    const amount = picker.getByLabel("Run cap (USD)");
    await expect(start).toBeDisabled();
    await expect(picker.getByText(/\/ game/)).toHaveCount(0);
    await amount.fill("121");
    await expect(picker.getByRole("alert")).toContainText("queue limit of $120.00");
    await expect(start).toBeDisabled();
    await amount.fill("12.50");
    await expect(start).toBeEnabled();
    await expect(picker.getByText("Run cap $12.50")).toBeVisible();
    await picker.getByRole("button", { name: "Per game", exact: true }).click();
    await expect(picker.locator(".bench-total summary")).toContainText("$120.00");
    await picker.getByRole("button", { name: "Whole run" }).click();
    await expect(amount).toHaveValue("12.50");
    const colors = await picker.locator(".bench-row").evaluateAll((items) => items.map((item) => getComputedStyle(item).borderLeftColor));
    expect(colors).toHaveLength(3);
    expect(colors[0]).toBe(colors[1]); // Sonnet Low and Max share a color.
    expect(colors[2]).not.toBe(colors[0]); // Luna has its own.
    for (const [i, color] of colors.entries()) {
      await expect(page.locator(".bench-results > div").nth(i)).toHaveCSS("border-left-color", color);
    }
    await expect(page.locator(".bench-agent").first()).toHaveCSS("color", colors[0]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await start.click();
    await expect(page.getByText(/40 seeds × 3 agents/)).toBeVisible();
    await expect(page.getByText(/Purple Stake/)).toBeVisible();
    await expect(page.getByText(/Run cap \$12.50 shared by all games and agents/)).toBeVisible();
    await page.getByRole("button", { name: "Confirm with your passkey" }).click();
    await expect.poll(() => server.confirms.length).toBe(1);
    expect(server.starts).toHaveLength(1);
    expect(server.starts[0]).toMatchObject({ preset: "full", count: 3, stake: "PURPLE", benchmark: {
      cap_scope: "run", model_cap: "12.50", infrastructure_cap: "0.40", variants: [{ preset: "sonnet", effort: "low" }, { preset: "sonnet", effort: "max" },
        { preset: "luna", effort: "medium" }],
    } });
  });
}
