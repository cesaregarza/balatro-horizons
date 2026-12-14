// Plain words for each code the Start games panel can show. The code stays beside its words,
// since the command line and the guides name it.
const MESSAGES: Record<string, string> = {
  BENCHMARK_SELECTION_INVALID: "Refresh the seed queue and agent choices.",
  BENCHMARK_PLAN_INVALID: "The launcher could not verify the seed queue or one of the agent configurations.",
  BENCHMARK_PANEL_INVALID: "The seed queue has changed or has the wrong number of distinct seeds.",
  BENCHMARK_MODEL_CAP: "The selected games exceed the model budget.",
  INVALID_BENCHMARK_WIDTH: "Reduce the worker count to fit the available games and cloud limit.",
  // The dashboard's answers.
  CLOUD_SETTINGS_INVALID: "The cloud settings file is missing or invalid.",
  CLOUD_LEDGER_UNREADABLE: "A cloud record on the server couldn't be read.",
  CLOUD_LAUNCH_PRESET_UNKNOWN: "The settings file has no preset by that name.",
  CLOUD_LAUNCH_COUNT_INVALID: "A launch takes from 1 game up to the worker limit.",
  CLOUD_LAUNCH_REQUEST_UNKNOWN: "The server has no request with this ID, so nothing was filed for it.",
  CLOUD_LAUNCH_BODY_TOO_LARGE: "The request was too large for the server to read.",
  INVALID_REQUEST: "The server couldn't read the request.",
  CLOUD_LAUNCH_REQUEST_REUSED: "This request was already sent with other terms or another passkey answer, so it was left as it was.",
  CLOUD_LAUNCH_BUSY: "A launch is already under way: a run is live, a request is waiting for the launcher, or one hasn't finished.",
  CLOUD_LAUNCH_PLAN_CHANGED: "The terms changed after the preview, so nothing started on the old ones.",
  CLOUD_LAUNCH_NOT_FILED: "The server couldn't save the request for the launcher, so nothing started.",
  CLOUD_LAUNCH_NOT_ISSUED: "The launcher hasn't issued terms for this request, so there's nothing to confirm.",
  CLOUD_LAUNCH_EXPIRED: "The confirmation expired before the launcher took it, so nothing started.",
  OWNER_NOT_ENROLLED: "No owner passkey is enrolled, so no launch can be confirmed.",
  OWNER_CONFIRMATION_INVALID: "The passkey's answer failed a check, so nothing started.",
  ORIGIN_FORBIDDEN: "The server refused a request from this page's address.",
  // The ledger's identity, which the dashboard and the launcher must agree on.
  CLOUD_LEDGER_UNIDENTIFIED: "The ledger has no identity file yet, so no launch can be bound to it.",
  CLOUD_LEDGER_IDENTITY_MOVED: "The ledger's identity file was made for another place, so it isn't trusted here.",
  // The launcher's answers.
  CLOUD_LAUNCH_RECONCILIATION_NEEDED: "A batch was left running while provider calls are off. An operator must reconcile it from the command line before anything else starts.",
  CONTROLLER_BUSY: "A command-line controller was running, so the launcher couldn't act.",
  CONTROLLER_IDENTITY_MISMATCH: "The ledger's identity changed after the terms were issued.",
  RUN_ID_EXISTS: "A run with one of this request's run IDs is already recorded.",
  // The launch gate.
  CREATE_UNRESOLVED: "A create may have made a Droplet that nobody has found yet.",
  CLEANUP_UNVERIFIED: "A run's cleanup isn't verified yet.",
  UNMATCHED_DROPLET: "A Droplet that no run record accounts for was found.",
  INVENTORY_UNVERIFIED: "The last Droplet inventory was incomplete.",
  RUN_OVERDUE: "A run is still live well past its deadline; its cleanup may have stalled.",
  CONCURRENCY_LIMIT: "Too few slots for this launch. Active benchmarks can reuse their workers for queued games.",
  INFRASTRUCTURE_BUDGET: "This run’s infrastructure budget can’t cover that many workers.",
  INFRASTRUCTURE_CAP_INVALID: "Choose a positive worker budget within this run’s limit.",
  // The preset and its model.
  MODEL_RUN_NOT_PAID: "The preset's model caps don't pass the paid-run checks.",
  MODEL_AGENT_UNKNOWN: "The preset names an agent the controller doesn't know.",
  CONFIG_OUTSIDE_HARNESS: "The preset's run config isn't part of the harness.",
  MODEL_KEY_MISSING: "The launcher needs a provider key for each selected model. Check the Claude and OpenAI credentials for this selection.",
  REASONING_UNAVAILABLE: "Choose a reasoning level supported by the selected model.",
  CLAUDE_LONG_CONTEXT_PRICING_NOT_CONFIGURED: "This Claude preset exceeds its priced input limit. Lower the token limit in its config.",
  MODEL_SOCKET_PATH_TOO_LONG: "A model run's socket path would be too long on this host.",
  // What only the launcher checks.
  HARNESS_TREE_DIRTY: "The launcher's checkout has uncommitted changes.",
  HARNESS_UNAVAILABLE: "The launcher's checkout couldn't be read or packed.",
  CLOUD_ACCESS_MISSING: "The launcher's provider access file is missing.",
  CLOUD_ACCESS_INVALID: "The launcher's provider access file is invalid.",
  BUNDLE_MISMATCH: "The provider's image doesn't match the bundle.",
  FIREWALL_NOT_RESTRICTED: "The provider's firewall isn't restricted.",
  PREFLIGHT_UNVERIFIED: "The provider preflight couldn't be completed.",
  PRICE_UNDERSTATED: "The provider's price is above the configured hourly price.",
  SIZE_NOT_OFFERED: "The provider doesn't offer the configured size in the region.",
  SSH_KEY_NOT_REGISTERED: "The provider has no registered SSH key for the controller.",
  // A run's own outcome.
  DEADLINE_TOO_NEAR: "Too little time was left before a run's deadline to create it.",
  NO_TIME_LEFT: "A create ran out of time before it was sent.",
  HOST_KEY_UNAVAILABLE: "A run's host key couldn't be made.",
  CREATE_FAILED: "The provider refused to create a Droplet.",
};

// A code's words once the cleanup it waited on is verified, where they differ from the above.
const SETTLED: Record<string, string> = {
  CREATE_UNRESOLVED: "The create's outcome was unknown at first. Its cleanup has since been verified.",
};

// Which check a passkey answer failed, in the order the dashboard and the launcher run them.
const CHECKS: Record<string, string> = {
  shape: "it wasn't in the form a passkey gives",
  type: "it wasn't a sign-in answer",
  challenge: "it signed another request's challenge",
  origin: "it came from another address",
  rp_id: "it was made for another site",
  user_present: "the device didn't confirm you were there",
  user_verified: "the device didn't verify you with Face ID or its passcode",
  credential: "it came from a passkey other than the owner's",
  signature: "its signature didn't verify",
};

export function launchMessage(code: string, settled = false): string {
  if (settled && SETTLED[code]) return SETTLED[code];
  if (MESSAGES[code]) return MESSAGES[code];
  if (code.startsWith("CERTIFICATE_")) return "No passed certificate matches this harness, bundle and run config.";
  return "The controller refused it; the code names why.";
}

export function checkMessage(check: string | null | undefined): string {
  const words = check ? CHECKS[check] : undefined;
  return words ? `The passkey's answer failed a check: ${words}. Nothing started.` : launchMessage("OWNER_CONFIRMATION_INVALID");
}

/** The ledger as a short ID, the first 8 characters, to check against the launcher's; or why
 * it has none, in plain words. */
export function ledgerWords(ledger: { id: string | null; state: string }): string {
  return ledger.id ? `Ledger ${ledger.id.slice(0, 8)}` : launchMessage(ledger.state);
}
