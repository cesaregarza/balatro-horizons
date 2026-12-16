import type { CapabilityTable, ModelConfig } from "../modelSelection";

export type Card = {
  id: string;
  label: string;
  face_down: boolean;
  rank: string | null;
  suit: string | null;
  effects: string[];
  counters: Record<string, string>;
  sellable: boolean | null;
  usable: boolean;
  min_targets: number;
  max_targets: number;
};
export type Offer = {
  id: string;
  label: string;
  kind: string;
  price: string | null;
  effects: string[];
  acquire_allowed: boolean;
  buy_and_use_allowed: boolean;
  min_targets: number;
  max_targets: number;
  face_down?: boolean;
  rank?: string | null;
  suit?: string | null;
};
export type PublicEffect = { label: string; effects: string[] };
export type Observation = {
  schema_version?: "1.0" | "1.1";
  episode_id: string;
  observation_id: number;
  phase: string;
  memory: string;
  available_action_types: string[];
  action_constraints: { reorder?: { areas: string[] } };
  remaining_budget: Record<string, number>;
  state: {
    progress: { ante: number | null; blind: string | null };
    resources: Record<string, string | number | null>;
    hand: Card[];
    jokers: Card[];
    consumables: Card[];
    offers: Offer[];
    revealed_blinds: {
      id: string;
      label: string;
      target: string;
      skip_allowed: boolean;
      effects: string[];
      status?: string;
      disabled?: boolean | null;
      skip_reward?: (PublicEffect & { acquisition_condition: "skip_this_blind" }) | null;
    }[];
    hand_levels: Record<string, string>;
    persistent_effects: string[];
    owned_vouchers?: PublicEffect[] | null;
    pending_tags?: PublicEffect[] | null;
  };
};
export type Action = Record<string, unknown>;
export type DecisionRow = {
  event_id: string;
  decision: number;
  action_number?: number;
  ante: number | null;
  blind?: string | null;
  phase: string;
  type: string;
  note: string | null;
  item?: string;
  effects?: string[];
  mode?: string;
  cards?: string[];
  targets?: string[];
  area?: string;
  ordered_objects?: string[];
  ordering_before?: string[];
  hand_types?: string[];
  score?: string;
  total_chips?: string;
  target_before?: string;
  target_after?: string;
  hands_after?: number;
  discards_after?: number;
  money_before?: string;
  money_after?: string;
  money_change?: string;
  jokers_after?: string[];
  jokers_added?: string[];
  jokers_removed?: string[];
  status?: string;
  rejection_code?: string;
};
export type RunSpendTotals = {
  accounted_usd: number | null;
  response_usd: number | null;
  reserved_usd: number | null;
  prior_usd?: number | null;
  combined_usd?: number | null;
};
export type RestorePlan = {
  parent_head: string;
  plan_hash: string;
  decision: number;
  requires_paid_authorization: boolean;
  source_compatibility: "same_source" | "compatible_update";
  costs: { accounted_usd: number; remaining_episode_usd: number | null; remaining_batch_usd: number | null };
  limits: { max_episode_cost_usd: number | "uncapped" | null; max_batch_cost_usd: number | "uncapped" | null };
  launches: { verification: 0; continuation: 1 };
};
export type RestorePreview = { episode_id: string; available: boolean; reason: string | null; plan: RestorePlan | null };
export type BudgetContinuationPlan = {
  parent_terminal_hash: string;
  plan_hash: string;
  decision: number;
  accounted_usd: number;
  additional_usd: 10;
  additional_available: boolean;
  additional_reason: string | null;
  new_cap_usd: number;
  source_compatibility: "same_source" | "compatible_update";
};
export type BudgetContinuationPreview = {
  episode_id: string;
  available: boolean;
  reason: string | null;
  plan: BudgetContinuationPlan | null;
};
export type BudgetContinuationInput =
  | {
      parent_terminal_hash: string;
      plan_hash: string;
      additional_cost_usd: 10;
      authorize_paid: true;
      accept_compatible_update: boolean;
    }
  | {
      parent_terminal_hash: string;
      plan_hash: string;
      combined_cap_usd: "uncapped";
      authorize_paid: true;
      confirm_uncapped: true;
      accept_compatible_update: boolean;
    };
export type DecisionLedger = {
  source_journal_head: string | null;
  manifest: {
    episode_id: string;
    parent_episode_id?: string | null;
    batch_id?: string | null;
    agent: string;
    evidence_kind: string;
    evaluation_eligible: boolean;
    fixture?: string | null;
    recorded_interface?: string | null;
    context_policy?: string | null;
    provider_wire_policy?: string | null;
    current_harness?: boolean;
    config?: {
      deck?: string;
      stake?: string;
      models?: Record<string, ModelConfig>;
      model_capabilities?: CapabilityTable;
    };
  };
  summary: { outcome?: string; reason?: string; cost_usd?: number } | null;
  spend?: RunSpendTotals;
  actions: DecisionRow[];
  uncommitted_actions: DecisionRow[] | null;
  pending_decisions?: DecisionRow[];
  rounds: { ante: number; blind: string; target: string; cleared: boolean }[] | null;
};
export type View = {
  episode_id: string;
  decision: number;
  stage: "observation" | "action" | "transition";
  observation: Observation;
  evidence_kind: string;
  evaluation_eligible: boolean;
  fixture: string | null;
  action_events?: { type: string; payload: unknown }[];
  transition?: Observation;
  terminal?: Record<string, unknown>;
  can_advance?: boolean;
  review_mode: string;
  exposure: Record<string, unknown>;
  trajectory: TimelinePoint[];
  navigation?: {
    decisions: number[];
    frontier_decision: number;
    frontier_stage: "observation" | "action" | "transition";
    at_frontier: boolean;
  };
};
export type TimelinePoint = {
  decision: number;
  phase: string;
  resources: Observation["state"]["resources"];
  progress: Observation["state"]["progress"];
  build: string[];
};
export type Episode = {
  episode_id: string;
  created_at: string;
  evidence_kind: string;
  deck: string;
  stake: string;
  branch: boolean;
  evaluation_eligible: boolean;
  fixture: string | null;
};
export type OperatorEpisode = Episode & {
  agent?: string;
  parent_episode_id: string | null;
  model_name: string;
  reasoning_effort: string | null;
  recorded_interface: string | null;
  context_policy?: string | null;
  provider_wire_policy?: string | null;
  outcome: string | null;
  reason: string | null;
  cost_usd: number | null;
  committed_actions: number | null;
};
export type Bootstrap = {
  operator_token: string;
  config: any;
  workbench: boolean;
  view_only: boolean;
  cloud_launch?: boolean;
  paid_credentials: Record<string, boolean>;
};
export type CloudAlert = { code: string; message: string; since: string; run_id: string | null; droplet_id: number | null };
export type CloudRun = {
  run_id: string;
  state: string;
  created_at: string;
  deadline: string;
  teardown_reason: string | null;
  // How the worker's game ended; the teardown reason says why the worker did.
  result: string | null;
  cost_usd: number;
  reserved_usd: number;
  settled_usd: number | null;
};
export type Variant = { preset: string; effort: string | null };
export type AgentChoice = {
  preset: string; agent: string; model: string | null; per_game_cap_usd: number;
  efforts: (string | null)[]; tool_history?: "calls" | null;
};
export type BenchmarkCatalog = {
  infrastructure: { budget_usd: number; per_worker_usd: number; max_workers: number };
  queues: { name: string; games: number; max_model_cost_usd: number; allow_run_cap?: boolean }[];
  agents: AgentChoice[];
};
export type BenchmarkSelection = {
  variants: Variant[]; model_cap: string; cap_scope?: "game" | "run"; infrastructure_cap?: string;
};
export type AgentRun = Variant & Omit<AgentChoice, "efforts">;
export type BenchmarkTerms = {
  workers: number; games_per_agent: number; variants: AgentRun[];
  model_cap_usd: number; model_reserve_usd: number; cap_scope: "game" | "run"; minimum_cap_usd: number;
};
export type Attempt = { attempt: number; role: "replaced" | "extra"; worker: number | null; state: string | null; outcome: string | null;
  ending: string | null; actions: number; paid_calls: number; model_usd: number; exposure_usd: number };

export type BenchmarkRun = {
  stake: string | null; archived: boolean;
  request_id: string | null; state: string; reason: string | null; created_at: string;
  workers: number; live: number; model_usd: number; model_cap_usd: number | null;
  infrastructure_usd: number; variants: AgentRun[]; queue: string | null;
  model_pending: boolean; exposure_usd: number; cap_scope: "game" | "run";
  games: { number: number; seed_number: number; worker: number | null; variant: number | null; state: string;
    // The position's other attempts, by their number there: each one replaced, and each redo
    // whose original's result stood. One with no result is named by how it ended, one still
    // playing by its state, and one that never started has no machine.
    previous?: Attempt[];
    result: string | null; import: string | null; outcome: string | null;
    scored: boolean; evidence: "native" | "synthetic" | "excluded" | null;
    actions: number | null; last_progress_at: string | null;
    model_usd: number | null; started_at: string | null; model_pending: boolean;
    paid_calls: number | null; exposure_usd: number | null }[];
};
export type CloudStatus = {
  benchmarks?: BenchmarkRun[];
  workers?: { live: number; max: number };
  read_at: string;
  ledger?: { id: string | null; state: string };
  launches: "ALLOWED" | "REFUSED";
  refusals: string[];
  alerts: CloudAlert[];
  inventory: { complete: boolean; checked_at: string } | null;
  budget_usd: { total: number; remaining: number; worst_case_per_run: number; historical_settled?: number };
  runs: CloudRun[];
};
// One agent's game at one launch position; the position is its only key.
export type PositionGame = {
  harness_revision?: string;
  play_seconds: number | null;
  state: "queued" | "playing" | "awaiting_import" | "ended" | "not_run";
  result: "win" | "game_loss" | "other" | "not_scored" | null; ending: string | null;
  ante: number | null; rounds: number | null; actions: number | null;
  model_usd: number | null; held_usd: number | null;
  // The displayed game's model cost is final, including any held charges.
  settled: boolean;
};
export type ProtocolTerm = "configuration" | "provider" | "tool_history" | "harness" | "scoring_policy";
export type BenchmarkScore = {
  combined?: boolean;
  // Whether a combined card's columns played under one value of each term; never the values.
  protocol?: Record<ProtocolTerm, "same" | "differs" | "not_recorded">;
  stake: string | null;
  finished: number; playing: number; awaiting_import: number;
  queue: string | null; created_at: string; state: string; paired: number;
  infrastructure_usd: number | null;
  rows: (Pick<AgentRun, "preset" | "agent" | "model" | "effort"> & {
    // Each declared commit of a revised column: its scored games and the spend measured on
    // them, null when a game has no spend record; held charges apart.
    harness_revisions?: { revision: string; games: number; model_usd: number | null;
      held_usd: number }[];
    planned: number; valid: number; wins: number; game_losses: number; other_endings: number;
    held_usd?: number;
    synthetic: number; win_rate: number | null; paired_wins: number;
    paired_win_rate: number | null;
    // Measured spend alone, then with charges held for calls no usage priced.
    paired_model_usd_per_game_range: { low: number; high: number } | null;
    on_frontier: boolean | null;
    mean_ante: number | null; mean_rounds: number | null; mean_actions: number | null;
    timed_games: number; median_play_seconds: number | null; longest_play_seconds: number | null;
    model_usd: number | null; model_pending: boolean;
  })[];
  // Each position in launch order, its games in the order of `rows`.
  positions: { position: number; games: PositionGame[] }[];
  // Launches on the same games and stake share a label: the first such launch's time. An
  // unverified launch stands alone.
  group: { label: string; stake: string | null; games: number; verified: boolean };
};
export type StudyListed = { plan_id: string; computed_at?: string; age_seconds?: number; stale?: boolean; error?: string };
export type StudyLive = {
  available: boolean;
  run_state: string | null;
  worker: { stage: string; state: string; actions: number; beats: number; started_at: string | null } | null;
  model_spend_usd: number | null;
  model_exposure_usd: number | null;
  model_cap_usd: number | null;
  infrastructure_usd: number | null;
};
export type StudyAttempt = {
  attempt: number; category: string; ante: number | null; rounds: number | null;
  cost_usd: number | null; cost_status: string; closed: boolean; surplus: boolean; live: StudyLive;
};
export type StudySlot = {
  label: string; deck: string | null; role: string | null; condition: string; replicate: number;
  state: string; outcome: string; attempts: StudyAttempt[];
};
export type StudyCondition = {
  name: string; planned: number; attempts: number; covered: number; wins: number;
  slots: Record<string, number>;
  win_count_range: { low: number; high: number; planned: number };
  covered_games_win_rate: number | null;
  cost_per_valid_game_usd: { mean: number | null; median: number | null; max: number | null; games: number };
  measured_attempt_cost_usd: number | null;
  surplus_attempts: number;
  categories: Record<string, number>;
  ante_reached: Record<string, number>;
  rounds_reached: Record<string, number>;
  max_episode_cost_usd: number | null;
  max_batch_cost_usd: number | null;
  spend: StudySpend;
};
export type StudySpend = {
  attempts: number; priced: number; total_usd: number | null; mean_usd: number | null;
  median_usd: number | null; min_usd: number | null; max_usd: number | null; stdev_usd: number | null;
  model_usd: number | null; infrastructure_usd: number | null; actions: number; model_usd_per_action: number | null;
};
export type StudyModel = { model: string | null; reasoning_effort: string | null; conditions: string[]; spend: StudySpend };
export type Study = {
  plan_id: string; computed_at: string; every_seconds: number; age_seconds: number; stale: boolean;
  live_read_at: string; study_policy: string; models: StudyModel[]; conditions: StudyCondition[];
  slots: StudySlot[]; unassignable_attempts: number;
};
export type LaunchPreset = { name: string; agent: string; paid: boolean; per_game_cap_usd: number | null };
export type LaunchCount = { count: number; refusals: string[]; shortfall_usd: number };
export type LaunchTerms = {
  stake?: string;
  benchmark?: BenchmarkTerms;
  count: number;
  run_ids: string[];
  preset: { name: string; agent: string; paid: boolean; per_game_cap_usd: number | null };
  infrastructure: {
    region: string; size: string; hourly_price_usd: number; max_run_hours: number;
    max_worker_hours: number; budget_usd?: number; per_game_usd: number; batch_usd: number; remaining_after_usd: number;
  };
  model: { agent: string; per_game_cap_usd: number; batch_cap_usd: number; model?: string } | null;
  // Only in the launcher's signed plan, never in a preview.
  harness?: { commit: string; native_fingerprint: string };
  bundle?: { name: string; sha256: string };
  certificate?: { generation: string; sha256: string } | null;
};
export type LaunchPreview = {
  benchmarks?: BenchmarkCatalog;
  request_id: string;
  ledger: { id: string | null; state: string };
  owner_enrolled: boolean;
  slots: number;
  presets: LaunchPreset[];
  preset: string | null;
  count: number | null;
  counts: LaunchCount[];
  terms: LaunchTerms | null;
  refusals: string[];
  preview_hash: string | null;
};
export type LaunchOptions = {
  challenge: string;
  rpId: string;
  allowCredentials: { type: "public-key"; id: string }[];
  userVerification: "required";
  timeout: number;
};
export type LaunchView = {
  request_id: string;
  state: string;
  final: boolean;
  code: string | null;
  reasons: string[];
  reconciliation_needed: boolean;
  create_cleanup_verified: boolean;
  notes: { at: string; code: string; check: string | null }[];
  terms: LaunchTerms | null;
  plan_code: string | null;
  expires_at: string | null;
  options: LaunchOptions | null;
  runs: { run_id: string; outcome: string; state: string | null; reasons: string[] }[];
};
export type RuntimeConnection = {
  ready: boolean;
  code: string | null;
  message: string;
};
export type RunInput = {
  agent: string;
  offline: boolean;
  deck: string;
  stake: string;
  seed: string | null;
  cost_override?: 10 | "uncapped" | null;
  confirm_uncapped?: boolean;
  model_settings?: Record<string, unknown>;
  model_revision?: string;
};
export type ReviewOpenInput = {
  episode_id: string;
  retrospective?: boolean;
  prior_seed_exposure?: boolean;
};
export type AnnotationInput = {
  start_decision: number;
  end_decision: number;
  judgment: string;
  horizons_in_tension: string[];
  mechanism_summary: string;
  alternative_actions: string[];
  confidence: string;
  evidence_event_ids: string[];
  annotation_id: string | null;
};
export type DecisionExportFormat = "json" | "jsonl";

// A refusal from the server: its code as the message, with the status and the whole body,
// which can carry more, such as a fresh preview or the name of a failed check.
export class ApiError extends Error {
  status: number;
  body: Record<string, any>;
  constructor(message: string, status: number, body: Record<string, any>) {
    super(message);
    this.status = status;
    this.body = body;
  }
}

let operatorToken = "";

export function setOperatorToken(token: string) {
  operatorToken = token;
}

function explorerPath(path: string) {
  return `/explore${path}`;
}

async function request<T>(path: string, method = "GET", body?: unknown, reviewToken?: string, signal?: AbortSignal): Promise<T> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  headers[reviewToken ? "X-Review-Token" : "X-BH-Operator"] = reviewToken ?? operatorToken;
  const response = await fetch("/api" + path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(data.error || data.detail || "Request failed", response.status, data);
  return data as T;
}

export const bootstrap = () => request<Bootstrap>("/bootstrap");
export const cloudStatus = () => request<CloudStatus>("/cloud/status");
export const benchmarkScores = () => request<BenchmarkScore[]>("/cloud/scores");
export const studyPlans = () => request<StudyListed[]>("/study");
export const studyPlan = (planId: string) => request<Study>("/study/" + planId);
export const launchPreview = (preset: string | null, count: number | null, stake: string) => {
  const query = new URLSearchParams();
  if (preset !== null) { query.set("preset", preset); query.set("stake", stake); }
  if (preset !== null && count !== null) query.set("count", String(count));
  const text = query.toString();
  return request<LaunchPreview>("/cloud/launch/preview" + (text ? "?" + text : ""));
};
export const launchRequest = (requestId: string) => request<LaunchView>("/cloud/launch/requests/" + requestId);
export type LaunchInput = { preset: string; count: number; stake: string; benchmark?: BenchmarkSelection };
export type StartInput = LaunchInput & { request_id: string; preview_hash: string };
export const benchmarkPreview = (input: LaunchInput) =>
  request<{ request_id: string; preview_hash: string; terms: LaunchTerms; refusals: string[] }>("/cloud/launch/benchmark", "POST", input);
export const stopChallenge = (id: string) =>
  request<{ expires_at: string; options: LaunchOptions }>("/cloud/launch/stop/" + id);
export const stopBenchmark = (id: string, expires: string, assertion: Record<string, unknown>) =>
  request<{ state: string }>("/cloud/launch/stop?expires=" + encodeURIComponent(expires), "POST", { request_id: id, assertion });
export const startLaunch = (input: StartInput) => request<LaunchView>("/cloud/launch/start", "POST", input);
export const confirmLaunch = (requestId: string, assertion: Record<string, unknown>) => request<LaunchView>("/cloud/launch/confirm", "POST", { request_id: requestId, assertion });
export const listEpisodes = () => request<Episode[]>("/episodes");
export const listOperatorEpisodes = (episodeIds: string[]) => request<OperatorEpisode[]>("/operator/episodes", "POST", { episode_ids: episodeIds });
export const restorePreview = (episodeId: string) => request<RestorePreview>("/operator/episodes/" + episodeId + "/restore");
export const restoreRun = (episodeId: string, input: { parent_head: string; plan_hash: string; authorize_paid: boolean; accept_compatible_update: boolean; confirm_uncapped?: boolean }) => request<{ episode_id: string }>("/operator/episodes/" + episodeId + "/restore", "POST", input);
export const budgetContinuationPreview = (episodeId: string) => request<BudgetContinuationPreview>("/operator/episodes/" + episodeId + "/continue-budget");
export const continueBudget = (episodeId: string, input: BudgetContinuationInput) => request<{ episode_id: string }>("/operator/episodes/" + episodeId + "/continue-budget", "POST", input);
export const startRun = (input: RunInput) => request<{ episode_id: string }>("/runs", "POST", input);
export const stopRun = () => request<{ stop_requested: boolean }>("/stop", "POST", {});
export const operatorStatus = (episodeIds: string[]) => request<any>("/operator/status", "POST", { episode_ids: episodeIds });
export const operatorRuntime = (signal?: AbortSignal) => request<RuntimeConnection>("/operator/runtime", "GET", undefined, undefined, signal);
export const saveSettings = (input: unknown) => request<any>("/settings", "PUT", input).catch((error) => {
  if (error instanceof Error && error.message === "RESERVED_MODEL_ALIAS")
    throw new Error("A model alias uses a built-in player name. Rename or remove it under Models & budgets before saving.");
  throw error;
});
export const openReview = (input: ReviewOpenInput) => request<{ review_token: string; view: View }>("/reviews", "POST", input);
export const openExplorer = (input: ReviewOpenInput) => request<{ review_token: string; view: View | null }>("/explore/sessions", "POST", { ...input, retrospective: true, include_view: false });
export const advanceReview = (token: string) => request<View>("/review/advance", "POST", {}, token);
export const revisitReview = (token: string, decision: number) => request<View>("/review/revisit", "POST", { decision }, token);
export const listDecisions = (token: string) => request<DecisionLedger>(explorerPath("/decisions"), "GET", undefined, token);
export const decisionDetail = (token: string, decision: number, technical = false, signal?: AbortSignal) => request<View>(`${explorerPath("/decisions")}/${decision}${technical ? "" : "?technical=false"}`, "GET", undefined, token, signal);
export const decisionTrace = (token: string, decision: number, signal?: AbortSignal) => request<any>(`${explorerPath("/decisions")}/${decision}/trace`, "GET", undefined, token, signal);
export const listAnnotations = (token: string, decision?: number) => request<any[]>(`${explorerPath("/annotations")}${decision === undefined ? "" : `?decision=${decision}`}`, "GET", undefined, token);
export const saveAnnotation = (token: string, input: AnnotationInput) => request<any>(explorerPath("/annotations"), "POST", input, token);
export const listReviewAnnotations = (token: string, decision?: number) => request<any[]>(`/review/annotations${decision === undefined ? "" : `?decision=${decision}`}`, "GET", undefined, token);
export const saveReviewAnnotation = (token: string, input: AnnotationInput) => request<any>("/review/annotations", "POST", input, token);
export type BranchCapability = { enabled: boolean; reason: string | null; requires_uncapped_confirmation: boolean };
export type BranchInput = {
  episode_id: string;
  decision: number;
  mode: "agent_continue" | "human_takeover" | "short_human_sequence" | "single_action_override";
  actions: Action[];
  confirm_uncapped?: boolean;
};
export const branchCapability = (token: string) => request<BranchCapability>("/review/branch-capability", "GET", undefined, token);
export const createBranch = (input: BranchInput) => request<{ episode_id: string }>("/branches", "POST", input);
export const compareBranch = (episodeId: string) => request<any>(`/operator/branches/${episodeId}/comparison`);
export const humanStatus = () => request<any>("/operator/human");
export const humanAction = (input: unknown) => request<{ queued: boolean }>("/operator/human", "POST", input);
export const listPanels = () => request<any[]>("/panels");
export const createPanel = (count: number) => request<any>("/panels", "POST", { count });
export const listBatches = () => request<any[]>("/batches");
export const createBatch = (input: unknown) => request<any>("/batches", "POST", input);
export const runBatch = (id: string, offline: boolean) => request<any>(`/batches/${id}/run`, "POST", { offline });
export const batchReport = (id: string) => request<any>(`/batches/${id}/report`);
export const batchExport = (id: string) => request<any>(`/batches/${id}/export`, "POST", {});

export async function download(path: string, filename: string, reviewToken?: string) {
  const response = await fetch("/api" + path, {
    headers: { "Content-Type": "application/json", [reviewToken ? "X-Review-Token" : "X-BH-Operator"]: reviewToken ?? operatorToken },
  });
  if (!response.ok) throw new Error("Public export download failed");
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  const disposition = response.headers.get("content-disposition");
  const suggested = disposition?.match(/filename="([^"]+)"/)?.[1];
  link.download = suggested || filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export const downloadDecisionExport = (token: string, format: DecisionExportFormat) =>
  download(`${explorerPath("/export")}/${format}`, "decision-export." + format, token);
