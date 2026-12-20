# Changelog

## 2026-12-20 — Reduce memory use on Linux workers

- The Linux bridge gives OpenAL a silent output device. The muted game had
  tried to restart five music streams every frame. With the fix the streams
  started once, with no more restarts across 4,362 observed frames.
- In a scripted Gold game on an 8 GB worker, changing the audio driver cut
  sampled peak anonymous memory from 2,811 to 510 MiB between starting the
  run and playing the first hand. Both checkpoint files matched byte for byte.
- The blind display reuses each label's graphics object while its text and
  font stay the same. Animation, layout and rendering run on the same schedule.
- The new Lua module requires a rebuilt mod bundle and fresh native evidence.
  Worker size, memory limit, agent prompts and benchmark settings are unchanged.

## 2026-12-18 — Overloaded providers are retried with backoff

- An overload or rate-limit error inside a response stream is now retried
  instead of ending the game. Overloads from the provider, in a stream or as
  a whole 503 or 529 answer, get 5 attempts about 5, 10, 20 and 40 seconds
  apart, with jitter. The cloud proxy's own 503s keep the short schedule.
- A stream error retries only when every code it holds, at either level, is
  a known passing one. A billing, quota or unknown code anywhere ends the game
  at once, and so does a 429 for a key, project or organization spend limit.
- Optional limits tune the overload schedule, which may wait at most 300
  seconds in one exchange. Left unset, they change no existing config's
  public view or hash.

## 2026-12-18 — Memory samples show where the game process's memory sits

- Each game memory sample now reads the game process's own memory maps: its
  resident, anonymous, private dirty, huge-page and swapped totals, and its
  mappings that hold anonymous pages, with their count and total and the five
  largest. The game's Lua heap can only sit below 2 GiB, so each mapping is
  placed below, across or above that line as a whole, and each placement gets
  its anonymous total. These classify whole mappings, not byte locations.
- No path, address or mapping name is kept. The maps are collected in a thread
  of their own, one at a time, and no sample or the episode's end waits for
  them. Each sample carries the last finished collection, so the maps lag by
  one sample. While one runs, the maps read `unavailable` with `in_flight`, or
  `timeout` past two seconds, and no new collection starts until it ends. Each
  result records when its collection started and how long it took.
- After a recovery restarts the game, maps read from the earlier game are
  thrown away and read `target_changed`, never shown as the new game's.

## 2026-12-18 — Compare models across benchmark launches

- Study & scores opens with all visible benchmark results. Select a model
  for the original scorecard or compare ante by position across models.
- The controller verifies which launches share the same games. The dashboard
  can compare them without access to private seed records.

## 2026-12-17 — Compare completed model runs across reasoning levels

- Added an opt-in historical comparison for complete panels across
  configurations and harness revisions with a matching native fingerprint.
  Strict publication remains the default.
- Study & scores lists each effort in one table. Model colors stay fixed,
  circle fill shows effort, and the outer ring marks the Pareto front.
  Combined panels offer both mean ante and win rate.

## 2026-12-17 — Memory samples by kind and by process

- Each game memory sample now splits the unit's memory into anonymous, file,
  shared and mapped-file memory, and gives each process name's resident
  memory and its anonymous, file and shared parts. Processes are named by
  their kernel name only, and one that exits mid-sample is counted and
  skipped.

## 2026-12-17 — Score benchmark games as they finish

- Cloud Workers and Study & scores show each verified result while the pool
  keeps playing. One background importer checks completed games. The idle
  pass still picks up pending work after interruptions.

## 2026-12-17 — Keep the image's daily upgrade away from running games

- Worker setup masks apt's daily download and upgrade, their timers and
  unattended-upgrades, lets an upgrade already running end, and proves each
  unit masked and stopped before its own apt. A worker that can't prove it
  fails setup and takes no game.
- A seeded game job that finds its game already begun, as when its unit is
  restarted mid-game, exits without writing anything, instead of resetting
  and deleting the running game. The game's own report stays as it was.

## 2026-12-16 — Continue after a worker disappears

- A running single-agent benchmark with a shared budget saves each chosen
  move privately on the controller. A replacement can replay it with the
  same model replies, tools, notes and Soul check, even if the original
  worker lost its archive. Replay stops on any mismatch before new calls.
  A failed replay discards only that position's temporary replies. Its
  next allowed attempt starts fresh on the same seed, deck and stake.
- Scores include the time and price of recovered decisions once. Each
  worker's actual charges remain on its own record. Play time excludes
  the replacement worker's reconstruction of previous moves.
- A worker near its deadline keeps playing if the launch gate would
  refuse its replacement. A completed benchmark retains any earlier
  stop reason in Cloud Workers.
- The controller can use its own input count for the immediately following
  identical request. This removes a duplicate trip to the provider.
- Random note and operation event IDs stay in the audit trail and no longer
  change the prompt when the same game is reconstructed.

## 2026-12-16 — Keep a benchmark moving after an interrupted move

- A seeded Linux game can replace a lost engine while its runner is still
  alive. It verifies the recorded history and plays the already chosen move
  without another model call. The same episode keeps its spend, memory and
  Soul check. Private receipts record each recovery attempt.
- Single-agent benchmarks with a shared budget use observed game times to
  avoid starting another game on a worker about to expire. A lost heartbeat
  can return a position to the queue once the machine is verified gone and
  its charges have closed.
- Stopped runs can retry several positions in parallel within the original
  worker count and remaining caps. Cloud Workers and Study & Scores show a
  completed benchmark when replacements have filled every score.

## 2026-12-16 — A stream that ended early

- A provider stream that ends cleanly before its final event is sent again,
  under the existing attempt bound, backoff and episode cost cap. Each broken
  attempt's reservation stays as exposure. Past the bound the game still ends
  `PROVIDER_STREAM_INCOMPLETE`.
- Stream error events, streams that break their own rules and the harness's
  own size cap still end the game at once.
- A broken stream's error record names the bytes received and the seconds
  elapsed since the send.
- The cloud model proxy sends a relayed stream in chunked framing, with its
  last chunk only when the provider's stream ended on its own. A stream the
  proxy cut, on its byte cap, a failed upstream read or a stop, reaches the
  worker as a lost response and is never sent again.

## 2026-12-16 — How a cloud game's process ran

- Every cloud play game keeps, privately with its episode, the tail of its
  request ledger and game log, how the worker stood as the episode began, and
  how systemd saw the game's unit end, including whether a stop began before
  the process exited.
- On a Linux worker, the harness samples the game unit's and the host's memory
  at each decision, off the decision path, from a sampler started with play. A
  sample that would wait is dropped.
- A child process packs these diagnostics into a candidate archive. The worker
  waits for it only for a fixed budget, and only when the deadline leaves room
  for the controller's poll and copy; only the worker puts a finished candidate
  within the import's limits and the free disk in place of the episode's own
  archive. Otherwise that archive stands, and the worker logs why.
- None of it reaches the status, the public journal, the agent or the review.
  The worker files take effect once the controller is deployed.

## 2026-12-16 — Partial pooled spend

- When a named revision's games have no spend record, a pooled card's scored
  model spend reads "recorded so far". The figure itself is unchanged.

## 2026-12-16 — Later commits in a named revision

- A named harness revision may list `later` commits whose games fill the
  launch's remaining gaps. A scored game is never replaced.
- A revised column shows each commit's scored games and their measured model
  spend, and labels its totals as pooled across those revisions.
- A fill that is itself a failed attempt, a repeated commit, and a game on an
  undeclared commit are each refused with a named code.
- A receipt with no later commits is unchanged. One that names later commits
  can't be read by an earlier release.

## 2026-12-16 — Benchmark context cap

- The benchmark agent's config may send up to its window less one full answer
  (1,017,232 input tokens). A tool call that follows a long answer no longer
  ends the game as `INPUT_TOKEN_LIMIT`.
- A model with a long-context tier may set an input cap above 272,000 tokens.
  A model without one is still refused as
  `CACHE_LONG_CONTEXT_PRICING_NOT_CONFIGURED`.
- The per-call hold at that config is 0.278884 USD, up from 0.02048 USD.

## 2026-12-16 — Benchmark play time

- Study & Scores shows the median and longest play time for each effort,
  how many scored games have timings, and the duration of each timed game.
  Existing games use their recorded episode times.

## 2026-12-15 — Large tool follow-ups

- A combined comparison is published only when every selected game shares
  its configuration, provider, tool-history mode, harness and scoring policy.
  The card names each term as same, differs or not recorded, and an earlier
  receipt still reads with that label. The selection must be an owner-only
  regular file.

- New requests use the provider stream size limit so encrypted reasoning
  can travel back with tool results. Explicit and saved limits, input
  token checks and spending caps still apply.
- A controller-verified comparison can finish a drained launch on a
  named harness revision. Scores labels the revision for each game,
  shows each revision's count and marks incomplete comparisons as partial.

## 2026-12-15 — Benchmark restarts

- A game cut off by its worker's lifetime, other than the worker's first, is
  requeued like a failure in play instead of stopping the run. A worker that
  ends after playing, with positions left, is replaced by a fresh one. A
  replacement the cap or the launch gate refuses is tried again while another
  worker of the run plays on, and stops the run with
  `REPLACEMENT_WORKER_REFUSED` once none is left.
- A worker failure followed by a restart counts as one game. Study & Scores
  uses the replacement for the result, model spend and Pareto comparison.
  Cloud Workers keeps every attempt in Game records and counts each toward
  the run budget.
- A single-agent run requeues a game that fails in play, up to
  `max_dnf_redos_per_position` times (2 unless set; 0 turns it off). The
  redo replaces the failure only if the import confirms it; a real result
  stands and the redo becomes an extra attempt in Cloud Workers.
- A restart stopped before its game existed is shown as never started and
  leaves the position open to another restart within what the run has left.
  A restart on a running run refuses when the live pool's settings differ
  from the failed game's.
- A run that's a source of the published comparison can't be restarted.
  Changing a published comparison means publishing it again.
- A private selection can bring completed runs and a matching earlier study
  into a single scorecard and model breakdown. Each position must have a
  verified native result at every reasoning level.
- A game with a spend record or an imported result counts as played in Study &
  Scores and Cloud Workers even when its record has no start time, as older
  records don't.
- A cost range whose ends round to the same cents shows enough digits to keep
  both ends apart. Ends that still agree at six places show the low end plus
  the held increment.
- Every refusal the model proxy makes names its check in the run's private
  spend record. A failed token count names its cause and whether it was the
  worker's count or the proxy's own count for a reservation, and keeps the
  provider's status as a number.

## 2026-12-11 — The Linux bundle's isolation file in the repository

- `native/linux/isolation.lua` is byte-identical to the one retained in the
  certified Linux bundle, where it replaces `HorizonsIsolation/isolation.lua`. The
  Windows bootstrap and its instrumentation check still read only
  `native/isolation`. [The cloud runner](docs/cloud-runner.md#the-bundles-mod-tree)
  gives the steps that stage the bundle's mod tree from public inputs and write
  its file map and digest.

## 2026-12-04 — Runs recorded before the Linux bridge restore only with their own release

- The operator accepted the recommendation that runs recorded before the Linux
  bridge restore only with the release that recorded them. The bridge changed the
  native layer, so Restore and budget continuation refuse them with
  `RESTORE_SOURCE_INCOMPATIBLE`. The eight upgrade groups that admitted earlier
  sources are retired with their tests and sections. See
  [restore compatibility](docs/restore-compatibility.md#runs-recorded-before-the-linux-bridge).

## 2026-12-04 — A Linux bridge to the game

- An environment now names its `platform`: `windows`, the default, or `linux`. On
  Linux the harness runs as root and starts the game as a transient unit run by an
  unprivileged user, sends its requests to the game's loopback port with the
  runtime's token, and hands each checkpoint to that user before a load. A run
  needs a certificate from its own platform; one without a platform counts as
  Windows. See [game interface](docs/game-interface.md#linux-bridge). Every test
  uses fakes; the first real launch is the Linux certificate's live run.
- Batch plans frozen before this change refuse with
  `BATCH_CONFIGURATION_CHANGED` because the configuration now includes the
  platform; freeze a new plan.

## 2026-12-01 — Retire the original design records, the test-server helper's own tests, and `bh doctor --json`

- The original contract folder and the research-input brief under
  `docs/contract/`, and the two research notes dated 2026-09-14 under
  `docs/research/`, are removed. They remain in git history at `d6f71e7`.
  `docs/evidence.md` still maps the AT acceptance IDs.
- The web tests that exercised the test-server helper itself, and the helper
  options only they used, are removed. No test of the dashboard changed.
- `bh doctor --json` is removed. It was parsed and never read.

## 2026-11-26 — Cloud runner: play one scripted game and copy its results back

- The worker now plays one scripted game after the game is ready, reports each
  committed move, and writes its results; the controller keeps a run alive only
  while the move count grows, copies the results back owner-only once play
  finishes, then tears the Droplet down, and `bh cloud status` shows how the copy
  went. See [cloud runner](docs/cloud-runner.md). No file in the execution
  manifest changed.

## 2026-11-25 — Cloud runner: install and start the game on the Droplet

- `bh cloud launch` now checks the SSH key, the firewall, the size, its price and
  the bundle before recording anything, creates the Droplet with a host key it
  pinned in advance, installs and starts the game over SSH, and tears the Droplet
  down once the game is ready; a lost DELETE acknowledgment and a Droplet deleted
  outside the controller now clear on a completed destroy action in the account
  action log. See [cloud runner](docs/cloud-runner.md). No file in the execution
  manifest changed.

## 2026-11-24 — Dashboard: a Cloud runs view and a view-only mode

- Add a Cloud runs tab that shows the report `bh cloud status` prints, from the
  same function now kept in the cloud package: active alerts first, launch
  refusals, the budget, the last inventory read and each run's cost, reservation
  and settled amount. `bh cloud status` gains the same per-run fields and the time
  it read the records. The new `GET /api/cloud/status` route reads the durable
  records on every request, creates nothing, and answers `CLOUD_LEDGER_UNREADABLE`
  or `CLOUD_SETTINGS_INVALID` instead of an empty list. See
  [dashboard](docs/dashboard.md#cloud-runs).
- Add `bh review --view-only`, which does not mount the routes that start or stop
  a run, save settings, plan, run or export a batch, or write an annotation, and
  hides their controls. It is refused together with `--workbench`. The mount
  counts become 27 flag-off and 48 flag-on.
- Treat a damaged cloud ledger as an error everywhere it is read: a path of the
  wrong type, a directory that cannot be listed, a run record whose history is
  missing or disagrees with its state, a `torn_down` record with no settled
  amount, a time without a zone, and negative or non-finite amounts. Non-finite
  budget or price settings are invalid. The dashboard answers 503
  `CLOUD_LEDGER_UNREADABLE` or `CLOUD_SETTINGS_INVALID`, and `bh cloud status`
  exits with an error instead of printing an empty report.
- Fix `bh --data-dir DIR review`, which ignored DIR and served the checkout's own
  data directory.
- Raise the Python CI job's time limit from 10 to 15 minutes.
- No file in the execution manifest changed; the native path and restore
  compatibility are untouched.

## 2026-11-24 — Cloud runner: a Droplet per run that is always torn down

- Add `bh cloud launch`, `status`, `cancel` and `reconcile` with a run ledger, a
  provider interface, a DigitalOcean API client and a fake provider. Settings live
  in `configs/cloud.yaml`. See [cloud runner](docs/cloud-runner.md).
- Tear a run's Droplet down on success, boot failure, a failed or partial create,
  the deadline, cancellation, a lost heartbeat, a controller error and a restart.
  A Droplet counts as gone only after the provider acknowledged our DELETE, then
  a 404 by ID and an empty run-tag listing; no earlier read proves anything.
- Fail closed: a run whose cleanup is unverified within the bound refuses every
  new launch until a later verified absence. An owner-tagged Droplet with no
  usable run tag, or a known ID that lost its tags, is never deleted; it holds
  launches, and no read clears it. Status alerts and its exit code derive from
  these durable blockers, through the gate's own function.
- Hold a create with no recorded Droplet ID and no 4xx unresolved, on every
  teardown path, with its reservation and slot, until its Droplet is
  found and its deletion verified. Empty reads and pending action log creates
  never clear it. Reconcile the owned inventory at startup and before each
  launch. Write the ledger durably against power loss, check ownership before
  deleting a known ID, reject malformed listings, and make `bh cloud launch` exit
  nonzero when an alert is active.
- Bound infrastructure spend with its own budget. Provider commands need
  `--allow-provider-calls`. Nothing was deleted; the native path is unchanged,
  and no file in the execution manifest changed.

## 2026-11-22 — Fable 5.2, GPT-6.1 and GPT-6.2, with presets for every model

- Declare `claude-fable-5-2`, `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra` and
  `gpt-6.1-sol` with their display names, efforts and refusals. `minimal` is refused for
  all four OpenAI models and `none` for GPT-6.2 and GPT-6.1 Sol; GPT-6.2 and GPT-6.1 Sol
  refuse any temperature, and GPT-6.1 Terra accepts one only at `none`.
- Keep each provider's model facts in one table keyed by model ID. The settings rules,
  display names and presets all read it; existing models keep their rules.
- Replace the Claude-only preset list with one **Preset** list for all eleven models,
  labelled by provider, with all four prices and pricing date 2026-11-22.
- Runs recorded at `68fe9fa` or `6b95c0c` restore through one source-gated upgrade
  group; see [restore compatibility](docs/restore-compatibility.md#model-tables-and-presets).

## 2026-10-27 — Layered request layout (CES-1214, CES-1215)

- Freeze `layered_decision_v1` with wire policies `openai_responses_v2` and
  `anthropic_messages_v2`. Requests run L0 (prompt, kernel, tools) → L1 (run
  configuration) → L2 (sealed decision message) → L3 (follow-up exchanges).
- State run-invariant request fields once in the rules kernel; decision messages and
  follow-up updates omit them while they hold the stated value.
- Keep the prefix breakpoint on first requests and add a rolling breakpoint on
  follow-ups, placed by each provider's rules: OpenAI keeps the previous exchange
  end marked for lookup; Claude marks only the latest user turn. OpenAI tool
  results are `input_text` blocks. `append_only_decision_v1` runs are not migrated.

## 2026-10-10 — Provider-runtime review corrections (CES-1222)

- Send only changed follow-up context fields, comparing with the last delivered
  snapshot. Stop repeating unchanged notebook text and constant guidance; remove
  retrieval metadata and obsolete eviction warnings from model input. Fold deltas
  in the inspector without rewriting raw evidence or retaining deleted notes.
- Name missing/unexpected schema keys for both providers. Route complete, metered
  malformed Claude tool JSON through the shared bounded correction loop; explicitly
  wrap only bad tool input for legal native continuation, preserving opaque blocks.
  Broken event envelopes, unknown usage and interrupted responses still fail closed.
- Pin early stream abandonment and runner-side delay clamping independently of
  the header parser. Keep explicit HTTP 408 rejection retryable, but drop automatic
  409 retries because unclassified conflicts need diagnosis. No paid call or native
  launch is included; native evidence is reused without activation.
- Freeze `tools_v8.5` and retire `tools_v8`. The runtime changes transcript
  retention, summary requests, provider strictness and retries, so `tools_v8`
  runs form a separate cohort: they are refused for execution like v7 and are
  no longer reported as the current harness.
- Reject Claude content blocks that start after the final `message_delta`; a
  late tool block no longer assembles as a well-formed response.

## 2026-10-09 — Shared decision transcripts and native provider runtimes

- Keep one `tools_v8` game interface with explicit OpenAI Responses and Claude
  Messages runtimes. Use the same canonical tools and full local validation;
  Claude's wire catalog is non-strict, while OpenAI retains strict tools.
- Freeze `append_only_decision_v1`: keep every delivered result and native
  continuation unchanged within a decision, append notebook/budget updates,
  and refuse overflow without eviction. Across-action memory and limits stay
  unchanged. This is a recorded behavioral revision, not old-run compatibility.
- Buffer native streams until complete terminal/usage evidence, classify each
  provider's billing and transient errors, honor bounded retry delays, and
  retain unknown spend. Free counting retries make no generation reservation.
- Explicitly request supported public reasoning summaries; opaque reasoning
  stays within the private decision transcript and never becomes tool input.
- Add offline conformance, privacy, restoration-refusal and failure fixtures.
  No paid canary, native launch, deployment or historical journal rewrite is
  included; older contexts keep their retained executor.
## 2026-10-09 — Provider reporting parity

- Normalize Claude ordinary/cache-read/cache-write input as disjoint categories;
  keep OpenAI input inclusive and output reasoning counted once. Missing usage
  remains unknown and never replaces spending-ledger evidence.
- Show supported returned Claude and OpenAI summaries consistently in ordinary,
  compact and technical views, with explicit absent/empty/redacted labels.
  Keep signatures, encrypted continuations and redacted blocks out of public
  projections without changing raw journals or reveal gates.
- Display recorded context and provider-wire policy metadata from hash-validated
  frozen snapshots. Historical missing fields remain unknown. This reporting
  change works independently of the provider-runtime implementation.

## 2026-10-09 — Anthropic organization-key workspace routing

- Read optional backend `ANTHROPIC_WORKSPACE_ID` through the shared Anthropic
  header builder for both token counting and generation. Keep workspace-scoped
  keys and OpenAI requests unchanged; remove duplicated counter authentication.
- Keep workspace identifiers out of prompts, frozen model settings and run
  records. Strip the value from offline checks and verify native subprocesses
  never inherit it. Document encrypted-secret injection for service launch.
- Preserve exact-source Restore compatibility for the deployed Claude release
  and previously admitted OpenAI/baseline releases without changing frozen
  protocols, paid authorization, caps, gameplay or native execution.

## 2026-10-08 — Claude models and cache-aware execution (#72)

- Add optional Settings presets for Fable 5.1, Opus 5.5, Sonnet 5.5 and Haiku 5.5
  with dated standard API rates. Saving is explicit and preserves other models,
  permissions and caps. The model form now reports save errors and can clear
  prior JSON settings or cache rates intentionally.
- Support per-run low through Max effort with adaptive thinking, validated
  before HTTP. Retain legacy manual thinking and unchanged V8 compact tools,
  signed/redacted within-decision continuation, output limits and no-resend policy.
- Add five-minute stable-prefix caching and disjoint ordinary/read/write/output
  billing. Reserve the highest input rate; unknown usage and unconfigured pricing
  keep the full reservation. Haiku's unconfigured >100k tier refuses locally.
- Preserve exact-source OpenAI/baseline Restore eligibility from #69/#71 without
  changing frozen inputs. Historical Claude behavior is not silently migrated.
- Verification uses mocked provider HTTP, synthetic games and browser tests;
  no paid call, native launch, credential change or deployment is part of this work.

## 2026-09-28 — Frozen deck/stake model context

- Deliver the selected public deck and stake in the stable rules prefix before
  the first decision for both providers. Freeze only the pair, without runtime
  paths, seeds or new model-facing hashes; defaults cannot change existing input.
- Preserve original protocol bytes through Restore and branching. Admit the
  exact deployed #69 source through a pinned one-way compatibility rule, keeping
  its legacy prefix unchanged; new snapshots reject mismatched continuation pairs.
  Funded children retain the same context and existing consent/receipt gates.
- Keep the single v8 tool interface. Add offline coverage for all 120 selections,
  both provider formats, caching-prefix stability, privacy and legacy/new recovery.
  Native execution is unchanged; reuse native evidence without new launches.
- Pin the selector browser check under delayed bootstrap and wait for the exact
  full option lists, fixing a CI hydration race without weakening coverage.

## 2026-09-28 — Independent deck and stake selection

- Replace the two launch presets with separate selectors for all 15 standard
  decks and eight stakes, backed by one browser/API catalog. Preserve in-memory
  drafts and show the chosen pair in the launch summary.
- Validate and freeze choices per run without changing saved defaults, historical
  records, paid-execution consent or cost ceilings. Retain legacy preset requests
  and reject ambiguous mixed requests. Native preflight refuses uncertified pairs
  before creating an episode.
- Add a one-process, unpaid startup/profile collector and explicit, dry-run-first
  coverage acceptance. Require measured coverage for all 120 pairs and current
  parent/source/environment bindings; preserve immutable prior certificates and
  existing restoration gates. This is not a harness interface upgrade.

## 2026-09-28 — Dashboard workflow and navigation

- Add an explicitly revealed operator library with searchable/filterable model,
  effort and run metadata, paginated continuation groups, mobile cards and paired
  descriptive comparisons. Preserve the blinded library and exposure accounting.
- Preserve tab/decision history, launch drafts, filters and assessment drafts;
  add exact one-based jumps, useful empty states, phone deep links and guarded
  backward navigation over already-revealed staged-review information.
- Show unfinished attempts and failure links without Dev mode, explain recovery
  eligibility before offering actions, and keep spending prominent. Move exports
  and technical inspection out of the primary workflow and load raw records lazily.
- Apply validated launch model settings per run without silently saving defaults.
  Show effective dollar ceilings, open new continuations directly, and surface
  active-worker navigation and Stop controls without changing consent or limits.
- Reuse bounded verified dashboard reads with source-identity invalidation; keep
  execution journals, export schemas, harness v8 and native recovery gates intact.

## 2026-09-26 — Do not resend requests after losing the provider response

- End an episode with non-retryable `PROVIDER_RESPONSE_LOST` on `ReadError` or
  `RemoteProtocolError`, retaining one unknown-usage reservation for the failed
  request. Preserve the distinct `PROVIDER_READ_TIMEOUT` reason for read timeouts.
- Replace blanket transport retries with the explicit connect/pool/write error
  allowlist. Unclassified transport failures now stop without an automatic retry;
  HTTP status handling, retry limits, dollar caps and settlement are unchanged.
- Extend offline tests across both providers and 8K/32K limits, pinning one
  request, one retained reservation, the terminal reason and sanitized journals.
  Campaign episode scheduling, streaming and in-flight Stop behavior are unchanged.

## 2026-09-26 — More output headroom for reasoning

- Raise the shared per-call output ceiling from 8,192 to 32,768 tokens, including
  reasoning, for new configurations. Both provider adapters use the same limit.
- Size non-streaming provider HTTP read timeouts from the configured output
  allowance at 36 tokens/second, rounded up with a 90-second minimum: 911 seconds
  at the new default. Leave connect/write/pool timeouts at 90 seconds, native
  game timeouts unchanged, and injected clients' timeout settings intact.
- Stop on `PROVIDER_READ_TIMEOUT` without automatic retries, retaining one
  unknown-usage reservation. Other transport failures retain bounded retries.
  Document longer pending-Stop latency; streaming and in-flight cancellation
  remain separate follow-ups.
- Preserve explicit saved/YAML limits and historical frozen allowances. This is
  a ceiling, not a generation target; dollar caps, actual-usage settlement, model
  effort and retry-attempt limits remain unchanged. Reservations include the
  larger worst-case output allowance. Saved operator limits need a separate update.
- Pin provider requests, reservation/settlement behavior and frozen-limit refusal
  with offline tests. No native code, paid calls or historical journals change.

## 2026-09-25 — Harness v8: compact model presentation

- Replace opaque public object handles and episode UUIDs in model input/tool
  arguments with stable integer references resolved by the backend. Preserve
  canonical observation/action journals, privacy boundaries and stale-action checks.
- Make `tools_v8` the single active harness interface. V7 runs retain their
  frozen protocol and require their retained executor; no version switch or migration.
- Remove model-facing audit hashes, event UUIDs and notebook checksums; report
  omitted history as a count. Deduplicate notebook-edit and target-selection prose.
- Co-locate current offer facts with upfront quotes, legality and obligations.
  Replace only an exactly duplicated latest memory receipt with one same-request
  reference; standalone history/helper pages remain complete. Preserve typed
  values, nulls, source qualifiers, historical labels and physical card order.
- Resolve human inspector tool labels and quoted prices from the recorded model
  request, preserving readable integer IDs alongside canonical journal handles.
- Project inspection/history receipts before UTF-8 pagination and reconstruct
  reference tables from the selected public prefix on restoration. Keep notes,
  effects, counters, gameplay facts and provider continuation artifacts intact.
- Project complete recent-event summaries before truncation. Share projected
  helper receipts across human and provider policies, including checkpoint memory;
  existing journal/checkpoint bytes are never rewritten. Pin feedback projection
  for both providers and resolve integer arguments with constant-time lookup.
- Freeze the new representation without rewriting older protocols. Pin existing
  source migrations to their reviewed release and refuse cross-format Restore;
  older runs require their retained executor. Native interface bytes are unchanged.

## 2026-09-24 — Explicit per-run cost overrides

- Add Current limits, $10 total and red Uncapped choices for new model runs.
  Uncapped requires an explicit “Are you sure?” confirmation. These choices
  never change saved defaults or enable paid execution.
- Add a read-only funding preview for cost-stopped standalone roots. $10 more
  means validated all-attempt spend plus $10, including retained reservations;
  Uncapped removes only the dollar ceiling. Stale previews refuse admission.
- Preserve the original run and create an unscored budget-continuation child
  with shared accounting and inherited call/action limits. Reconfirm Uncapped
  when restoring an unfinished uncapped run. Missing caps still refuse paid work.
- Add an exact-source compatibility upgrade from the deployed 16× release
  `8807caf`, with explicit acceptance and a private child proof. Native bytes,
  single checked replay and historical protocol records remain unchanged.
- Cover funding, confirmation, stale attempts, frozen-source mutations and
  browser guards with offline tests. No deployment, Windows access or paid calls.
- Reconfirm inherited Uncapped limits on every branch mode and enforce current
  paid enablement for model branches. Refuse uncapped saved/YAML/batch defaults.
- Require explicit paid consent for every funding POST and CLI start. Bound
  numeric caps to $1,000,000, preserving historical integer-to-float serialization.
- Check $10 eligibility separately, refuse empty child journals by name, and
  pin exact retained-reservation accounting plus the full migration delta.

## 2026-09-24 — Visible 16× game speed

- Raise the dedicated launcher's game-speed multiplier from 1× to 16× without
  installing another mod or enabling headless/fast animation skipping.
- Report actual game speed through the private native identity and refuse
  missing or mismatched values. Label new release evidence with its 16× scope;
  retain fresh source/environment certification and frozen-checkpoint gates.
- Pin launcher settings, live Lua speed reporting, runtime refusal, and
  certificate metadata with offline regressions. No paid calls are added.
- Add a dry-run-first runtime instrumentation update with checksum-verified
  backup and explicit rollback; dependency reinstalls and Steam access are not
  needed for the speed change.
- Fix the native action fixture's skip-reward branch to inspect the observation
  after skipping the blind. Pin both pack and non-pack paths; settling and
  gameplay policy are unchanged.

## 2026-09-23 — Restore unfinished runs (#58)

- Add a workbench-only run-level Restore preview and explicit confirmation in
  Decision Explorer. Resume the latest safe pre-decision checkpoint through the
  existing single checked replay; never launch preliminary verification games.
- Support compatible older source revisions with immutable child-only proofs,
  preserving the historical protocol bytes and original model, knowledge and
  limits. Compare native bytes and whole-module execution ASTs with exact
  one-way historical migrations, including branch, budget and recovery code;
  missing history, changed execution contracts and retired protocols refuse.
- Share all-attempt spending and call limits across restoration children, retain
  unknown-usage reservations, and show inherited plus current spend up front.
  Preserve parent journals/checkpoints and mark every restore child unscored.
- Refuse stale plans, busy workers, unresolved actions/children, completed games,
  unsupported campaign/intervention lineage and exhausted caps before launch.
  Refuse actual `GAME_LOSS` outcomes on both roots and restore children. Share
  ledger row validation and own-terminal accounting with budget continuation.
- Publish only historical commit IDs in restoration provenance; document the
  private-record trust boundary and inherited proof scope for ordinary branches.
- Cover preview/authorization, interruption, source mutation, replay-before-pay,
  private-safe exports and the browser confirmation flow with offline fixtures.
  No deployment, Windows access, native run or real provider call in this change.

## 2026-09-23 — Single-restore recovery (#56)

- Replace ordinary branch and budget-continuation certificate admission with
  journal-bound recovery inputs. Replay the native prefix once and continue in
  the same owned process; no extra verification launches or future suffix.
- Preserve native release/profile and frozen source/protocol gates; reject
  missing private evidence, mismatches, evaluator fixtures, and unknown action
  status before provider execution. Reconstruct only the selected ancestry.
- Remove mandatory verification controls from review; keep explicit diagnostics
  and three-pass release evidence separate. Report the inline recovery policy
  in public exports without claiming an advance pass or changing prior records.
- Keep caps, authorization and shared-budget accounting unchanged. This does
  not migrate older frozen-source runs or authorize deployment or paid calls.
- Keep the release collector's certificate-backed scripted branch explicit,
  separate from production recovery, so release certification can bootstrap.

## 2026-09-23 — Run spend first

- Lead Decision Explorer with a prominent, live-updating API-spend total in USD;
  reuse the display in opt-in operator live status. Preserve sub-cent amounts.
- Separate recorded response costs from pending/unknown-usage reservations,
  keep terminal totals authoritative, and label unavailable breakdowns and stale
  explorer updates. Never describe harness estimates as confirmed invoices.
- Remove the buried outcome-card cost and duplicate operator cost aggregation.
  Leave paid execution, journals, exports and prospective review unchanged.

## 2026-09-22 — GPT-6 Sol and Luna model options

- Add opt-in, single-model configurations with verified standard input, output,
  cache-read and cache-write rates; keep existing aliases, defaults and budgets.
- Expose both models' full reasoning choices in the capability-driven selector;
  reject minimal effort and reasoning/temperature combinations before sending.
- Pin request shape, category accounting, long-context refusal, additive
  registration and browser persistence with offline-only tests. No paid calls,
  native execution, historical configuration changes or certificate changes.

## 2026-09-22 — Disposable session expiry classification (#42)

- Add `bh evidence plan/collect --session-expiry-only`: reuse the unchanged
  excluded interruption fixture for at most one replay, close its owned game,
  then end only a disposable WSL command and observe real socket disappearance.
- Refuse a shared operator socket, verify the next repetition fails its real
  registration preflight without another launch, and restore registration bytes.
- Preserve the prior seven-launch receipt and historical source identities;
  check journals and certificates remain unchanged. No selection-policy change,
  WSL shutdown, socket deletion, provider call, or restoration certification.
- Keep socket/ancestry proof separate from disposable-process lifecycle, below
  the owner's per-file size limit, without changing fault or replay sequencing.
- Distinguish unreadable/mismatched fixture receipts and invalid socket types or
  owners from session expiry; test real Linux child start-time rejection and the
  existing immediate debugger exit-policy ordering. Document private receipt
  handling and operator-only cleanup of a surviving disposable command.

## 2026-09-22 — Bounded replay interruption study (part of #42)

- Add `bh evidence plan/collect --interruption-only`: at most seven owned
  launches, single-send acknowledgement loss, deliberate native divergence,
  and an independently bounded game hold, with immutable sanitized receipts.
- Reuse existing replay comparisons without writing or selecting certificates.
  Preserve fail-closed policy, historical hashes, and the fixture journal.
- Explicitly exclude actual WSL socket expiry from this partial study; offline
  preflight/cleanup tests do not establish native classification or close #42.

## 2026-09-22 — Shared private-file destination checks (#50)

- Move the credential writer and destination checks to `storage/private_files.py`
  and use that same owner for Windows session registration; remove its duplicate
  writer while preserving exact registration bytes and credential apply output.
- Refuse symlinked ancestors/files and non-directory/nonregular destinations
  before touching link targets. Preflight session CLI registration and worker-lock
  paths before lock creation; keep failure output sanitized.
- Create the private parent with mode 0700 and files with 0600. Frozen credential
  and session tests remain unchanged; new cases use disposable Linux fixtures.

## 2026-09-22 — Bounded admission and explicit menu regression guards (#51)

- Bound the competing-worker request wait and release its guard before joining
  the request thread, so blocking admission fails without hanging the suite.
- Make an unexpected RPC poll from an identity-verified, idle menu fail with an
  explicit assertion; keep menu readiness distinct from gameplay readiness.
- Document the connection diagnostic's temporary registration rename and
  hard-kill recovery window, and the accepted #25 fixture's limited native scope.

## 2026-09-22 — Credential apply failure reporting (#48)

- Preflight both credential and service-drop-in destinations before replacing
  either file. A refused second destination leaves prior credential bytes intact.
- Report sanitized per-file replacement state on partial apply, including an
  error after a rename. Do not promise crash-atomic two-file updates or restart
  the service automatically; preserve success/preview output and private modes.
- Pin the five credential refusal codes requested by the #23 owner review and
  document explicit recovery. Tests use disposable files and fake values only.

## 2026-09-22 — Run execution and export ownership (issue #44)

- Split `RunService` execution preparation/locked lifecycle into
  `service_execution.py`; lock admission, native preflight, game cleanup, and
  terminal failure accounting remain ordered at the service boundary.
- Pass a typed execution request with service-owned policy decoration, and keep
  the frozen-rules path explicit rather than deriving it from the worker lock.
- Moved human and intervention policy wrappers into `workbench/policies.py`;
  `service.py` keeps the orchestration import and public compatibility names.
- Extracted batch-slot affordability preflight without changing stop, reservation,
  session validation, or execution ordering.
- Split public episode snapshot assembly into `evaluation/export.py`; report
  rendering retains the public privacy scan and provider-payload projection.
- A service fallback after `episode_start` now records incomplete accounting;
  decision exports refuse `EXECUTION_TERMINAL_INCOMPLETE` before exposure instead
  of reporting a false count mismatch. Share recovery reasons between review
  accounting and the budget ledger; cover fallback and pre-accounting corruption.

## 2026-09-22 — Branch review action accounting (#43)

- Keep decision exports and `bh summarize` episode-only while publishing explicit
  own/inherited/total committed-action counts from verified public ancestry.
  Preserve runner lineage totals and own-only recovery/pre-start terminal totals.
- Cover nonzero-prefix branches, nested branches and budget children through
  JSON/JSONL and CLI reports; preserve privacy scans and reject genuine count or
  ancestry mismatches. No native execution or research metric changes.

## 2026-09-22 — Budget continuations ported to the current packages (PR #25)

- Addressed the narrow follow-up bounce: preserve operational probe errors when
  cleanup also fails, retain sanitized cleanup diagnostics, pin review-export
  provenance, record the root campaign cap, and compare frozen skill presets.
  Corrected stale overview links, route counts, and documented continuation limits.
- Added `bh evidence plan/collect --continuation-only` for a bounded unpaid
  initial-blind fixture plus three fresh-process probes, without backend
  deployment. Immutable receipts preserve failures and explicitly exclude
  cost-stopped-root or later-phase certification.
- Integrated current main, including #23, without rebasing the published branch.
  Budget preparation and ledger reconciliation now live in `workbench/`; probe
  certification and its native identity live in `evidence/`.
- Preserved all-attempt spend, retained-reservation reconciliation, zero-spend
  child ordering, strict frozen-protocol identity, and probe/ordinary-certificate
  isolation. Native admission uses explicit session preflight and the worker's
  nonblocking reservation. Budget routes exist only with the workbench enabled.
- Replaced `scripts/continue_budget.py` with `bh continue-budget`. Its read-only
  plan consumes sanitized saved-versus-certified status, using the probe pointer
  for cost-stopped roots. Retired the unconsumed latest-model selector and folded
  the standalone budget guide into the dashboard/evidence layer guides.
- Ordinary replay failure classification remains unchanged; #42 tracks the
  ambiguity separately. Offline fixtures and CI do not establish the fresh,
  source-bound native continuation proof required before this PR leaves draft.

## 2026-09-22 — Explicit credentials and Windows connection (PR #23)

- Added `bh evidence plan --connection-only` and `bh native diagnose
  --connection --report PATH` for one owned calibration launch, fail-closed
  unregistered RPC, registration refresh, same-process RPC reconnection, and
  cleanup. Immutable receipts bind the source and environment without granting
  capability or replay certification; offline doubles cover failure cleanup.

- Integrated current main without rewriting the published PR history. Ported
  session isolation to `game/transport.py`, runtime status to the split API and
  run-library screen, and credential configuration to `bh credentials`.
- Native admission requires explicit owner-only session registration; every new
  bridge process excludes provider credentials and proxy environment variables.
  Refreshing the session starts no process and does not restart the backend.
- Frozen batches retain their original native/synthetic evidence kind after a
  failed session preflight. Explicit session expiry aborts replay verification
  without replacing a passing certificate; other transport failures remain
  conservatively failed replay evidence. Worker contention fails promptly.
- Folded `docs/runtime-connection.md` into the layer guides and removed the
  standalone credential script in favor of its tested package command.
- Offline checks do not supply the fresh source-bound native launch/RPC proof
  required before this PR leaves draft. No prior certificate is reused here.

## 2026-09-21 — Operational commands move into the package (issue #40)

- Moved the nine import-loaded scripts into `cli/` modules with `bh` homes;
  their tests now import package modules and retain their behavioral properties.
- Kept `scripts/check_offline.py` as the two-line CI entry point, preserving
  the Python and web lane commands. Native bootstrap remains unchanged.
- Moved worker status to `bh review status`, separate from environment doctor
  checks, and browser-native verification to `web/scripts/` with its existing
  web unit-test consumer. Retired the other Python script entry points.
- Parser registration preserves existing command behavior, including paid-call
  opt-in, caps, native diagnostic sequencing, and install/rollback safeguards.
  Installer runtime defaults now come from the shared environment definition.
- This packaging change supplies no new native or paid-provider certification.

## 2026-09-21 — Documentation consolidation (PR #39; issue #17)

- Consolidated the README, architecture, game-interface, harness, dashboard,
  and evidence guides; historical records now live here newest-first.
- Deleted the 19 retired loose docs (`cache-diagnostics`, `cache-fix`,
  `campaign-budget-fix`, `current-costs`, `dashboard-performance-and-modifiers`,
  `decision-summaries`, `defaults-refactor`, `dev-inspector`,
  `frozen-agent-protocol`, `harness-efficiency-audit`, `harness-reliability`,
  `harness-skills`, `implementation-handoff`, `input-reconciliation`,
  `live-decision-explorer`, `native-audit`, `native-mod-feasibility`,
  `public-information-v1.1`, and `release-2026-09-16`). PR #39 records the final
  per-package line totals against its reviewed base.
- Preserved the contract, Balatro guide, third-party notice, and research
  reconciliation/return handoff files byte-for-byte. The observer UX proposal
  remains parked and was not silently adopted or dropped.
- B1–B3 are implemented. B4/B5 and the unfinished B6 items remain in the
  implementation-handoff backlog below; the script collapse is recorded here.

## 2026-09-21 — Script collapse (PR #39; issue #17)

- `probe_prompt_cache.py` (introduced 2026-09-15, `f85b348`) asked whether a
  bounded API-only probe demonstrated reusable prompt input; recorded traces,
  not a one-shot live probe, remain the accepted evidence.
- `audit_cache_layout.py` (2026-09-15, `f85b348`) asked whether recorded public
  requests shared a stable cache prefix; the historical audit established the
  comparison method, now documented in the harness guide.
- `audit_transcript_efficiency.py` (2026-09-15, `f85b348`) asked where verified
  public transcripts spent tokens and bytes; the answer was to improve
  presentation and measure caching separately, not enlarge the prompt.
- `inspect_game.py` (2026-09-15, `f85b348`) asked which selected proprietary
  source lines supported native-interface diagnosis; source fingerprints and
  the typed game boundary now carry the durable result without extracted files.
- `verify_cost_evidence.py` (2026-09-16, `f66a533`) asked whether completed
  native public journals persisted costs and reconstructable receipts; the
  public cost and transaction contracts now own those invariants.
- `verify_gated_run.py` (2026-09-15, `f85b348`) asked whether ordinary certified
  startup could finish with calibration disabled and no provider spend; the
  recorded answer was yes for its pinned configuration, not a general native
  certification claim.
- `audit_run_notebook.py` (2026-09-18, `b51c0be`) asked whether persistent notes
  were actually delivered and exposed; the append-only journal and review
  service remain the authoritative record.
- `source_metrics.py` (2026-09-20, `21f7486`) asked for reproducible Python/Lua
  size and function metrics during the restructure; the bounded review was
  completed and the one-shot reporter has no runtime consumer.
- Moved `decision_summary.py` and `summarize_run.py` into the `bh summarize`
  package command, including descriptors in the installed wheel, and moved
  `native_patches.py` to `game/patches.py`.
- `bh summarize` follows the shared CLI convention: output failures return 1
  with `SUMMARY_OUTPUT_EXISTS` or `SUMMARY_OUTPUTS_MUST_DIFFER`, and success
  prints a JSON result instead of the script's `Recorded N actions in …` line.
- `inspect_divergence.py` moved to `bh evidence inspect` in PR #38; it answers
  which public boundary first diverged without printing private values.
- Four load-bearing operational exceptions remain separate:
  `configure_workbench_session.py`, `diagnose_native_startup.py`,
  `install_candidate.py`, and `verify_browser_native.mjs`.
- Nine retained operational-script tests still load their script boundary
  directly. Issue #40 owns their package moves, with property-preserving tests.

## 2026-09-21 — Native evidence pipeline (PR #38)

- Moved collection/certification responsibilities behind `EvaluatorSession`,
  preserved public/private evidence separation, and retained explicit reuse
  requirements. Native execution and paid-provider verification remain operator
  work, not documentation acceptance.

## 2026-09-21 — Harness money and loop consolidation (PR #36; issue #14)

- Merged reservations and durable batch scheduling into `harness/money.py`,
  with one `REFUSAL_OUTCOMES` table, explicit `Spending.retain`, and required
  ledgers for named episode-loop phases.
- Moved harness helpers under `harness/`, removed the replaced runner, agent
  package, and scheduling module, and documented reserve-before-send and
  campaign-versus-episode semantics in `docs/harness.md#money`.
- `episode_start` now sits inside the episode-loop `try` block, so a journal
  failure while recording it is classified and closed with the run instead of
  escaping before a terminal record.

## 2026-09-21 — Dashboard boundary (PR #37)

- The dashboard split keeps exploration, settings, batches, reports, and
  retrospective annotations available by default; staged review, branches,
  takeover, and verification remain workbench-only. Budget continuation belongs
  to PR #25 and is not enabled by this restructure.
- Action descriptions changed from `Face X` to `Select X`, `Choose X` to
  `Choose X from pack`, `Buy Joker and use immediately` to `Buy & use Joker`,
  and `model_turn` to `Model calls before game action`.

## 2026-09-20 — Game boundary (PR #28; `21f7486`)

- The game boundary uses typed sessions, public action contracts, private raw
  evidence, and explicit native settlement/error taxonomy. Previous native
  certificates require matching source and environment fingerprints.

## 2026-09-18 — Harness interface v7 (`aad111d`)

- v7 became the sole frozen harness interface. Prompt, guide, skills, provider
  capability, memory policy, and delivered limits are captured per episode;
  retired generations remain in the historical section below.

## 2026-09-16 — Release handoff (`31c0822`)

- The deployed implementation was
  `7f1796bdd1e9570d6acbbbfc677680031f4920facb2c1f894d908f69c3009518`;
  the environment was
  `ae2d734c8a56587033d6f4b131f2f3c068c5cad47979a1e19cd47f925682ac69`.
- The operator authorized $5 per run / $10 total including failed attempts in
  campaign `protocol-release-20260916`, with the shared durable ledger at
  `private/protocol-release-20260916/spending.json`. This records the historical
  authorization; it grants no new paid execution.
- Terra smoke episode `94495564883a4ed3a5a0a3944b3fb2f1` ended `GAME_LOSS` /
  `VERIFIED_ENGINE_TERMINAL`, with `evaluation_eligible: false`, 86 committed
  actions, $0.7715538 all-attempt cost, and no unresolved reservations.
- The rollback source/runtime/evidence set and logs were saved under
  `private/release-backup-20260916-B3/`. Read-only status is
  `uv run scripts/smoke_openai.py --status --campaign protocol-release-20260916`;
  it records review exposure and makes no provider call.
- Native action/replay/branch and browser evidence passed for that pinned
  configuration. Anthropic live compatibility, headless equivalence, new
  checkpoint scope, and scientific evaluation remained separate gates.

## 2026-09-16 — Implementation handoff (`2ab1730`)

- Part A defined durable campaign funding stops, model-specific reservations,
  episode-versus-campaign outcomes, rerun/crash recovery, and actual export
  coverage. B1–B3 shipped; the following backlog remains explicitly separate.
- B4: a UI-equivalent hand preview may expose only the selected hand's visible
  name and base chips/multiplier, never a final-score oracle, hidden-card
  inspector, move ranker, or selection search; native parity and nonmutation
  evidence are required.
- B5: context, memory, and note experiments remain hypotheses. Keep byte bounds
  separate from token limits and funding; never lower a byte threshold on the
  basis of measured tokenizer counts. Compare validity, coverage, costs, and
  full-run outcomes under matched conditions.
- B6: seed-bootstrap diagnostics and public offline CI shipped. Funding
  amendments and a separate native-release CI lane remain unimplemented;
  frozen batches still reject changed configuration. Research rubric changes
  remain versioned operator decisions, never retroactive relabeling.

## 2026-09-16 — Frozen agent protocol (`d7f4265`)

- `agent-protocol.json` freezes delivered prompt, knowledge, settings, and
  limits; legacy checkpoints missing a snapshot fail closed. Current rules
  live in `docs/harness.md`; historical prompt text remains below.

## 2026-09-16 — Defaults refactor (`9e51725`)

- Shared defaults have one Python owner, preset overrides, and explicit
  token/byte/cost distinctions; an override does not rewrite a frozen episode.

## 2026-09-16 — Campaign budget fix (`2ab1730`)

- Campaign funding interruption remains unresolved scheduling state; an
  episode-only cap remains a valid bounded non-win. Costs and unresolved slots
  stay visible in reports and public exports.

## 2026-09-16 — Dashboard performance and modifiers (`46e8096`)

- Status reads use cache invalidation at the run boundary, while card modifiers
  retain distinct visual treatment and current public prices.

## 2026-09-16 — Harness reliability (`f5ff6e3`)

- Settlement visibility, omitted-row behavior, absent-interest-as-zero, and
  the `ROUND_EVAL` close event remain explicit evidence invariants.

## 2026-09-15 — Harness efficiency audit (`f85b348`)

- **Question:** what measured input or budget friction should be addressed before
  another paid run? **Method:** audit three recorded journal/provider traces,
  usage categories, serialized component sizes, helper deliveries, and costs
  without reading seeds or opaque provider content. **Answer:** prioritize
  clearer offered-tag versus acquired-tag and monetary-headroom presentation;
  measure stable-prefix/cache changes separately. The traces do not establish
  that a larger prompt, more reasoning, or the harness caused an outcome.

## 2026-09-15 — Cache fix (`f85b348`)

- Prompt-cache handling remains bounded by provider usage categories and
  conservative reservations; old traces are not relabeled as savings evidence.

## 2026-09-15 — Cache diagnostics (`f85b348`)

- Recorded-request comparisons use an episode-local stable-prefix baseline;
  measured cache categories do not establish savings or authorize a paid probe.

## 2026-09-14 — Input reconciliation (`f85b348`)

- Reconciled the contract and supplied research around full native runs,
  public observations, prospective review, and certified interventions.
  Separate mechanics knowledge, trajectory exposure, and harness assistance;
  automatic horizon scores and broader research claims remained proposals.

## 2026-09-14 — Native mod feasibility (`f85b348`)

- Native mods were a feasibility path for public observations and explicit
  actions; calibration/debug capabilities remain outside the agent boundary.

## 2026-09-14 — Research reconciliation and return handoff (`f85b348`)

- The full operator decision/reconciliation and return handoff remain verbatim
  at `docs/research/reconciliation-2026-09-14.md` and
  `docs/research/return-handoff-2026-09-14.md`. Read both before changing
  research measures or annotation/navigation semantics.

## Harness interface history

Operator decision 2026-09-18: v7 became the sole harness interface. The current prompt now lives at `configs/prompts/harness.txt`; the retired generations remain here as exact historical text.

### operate_v1 — retired

Last prompt change: `f85b3483da5c59a930307b01a3f2dc244e12439c` (2026-09-15).

```text
You are playing one Balatro run. Your objective is to maximize the chance of
winning the configured run within the available interaction and inference
budgets. The observation and tools define the information available to you.
Choose your own strategy. Resources and intermediate scores are not separate
objectives. You may consult the provided rules and public history and use the
arithmetic tool. You cannot restart, inspect hidden state, or access the future.
Return exactly one permitted operation using the current observation ID.
You may maintain bounded notes for your own future decisions. Explanations
are optional and are not graded.
```

### tools_v2 — retired

Last prompt change: `f85b3483da5c59a930307b01a3f2dc244e12439c` (2026-09-15).

```text
Play this Balatro run using the available tools. Your objective is to maximize
the chance of the ordinary Ante 8 win within the interaction and inference budgets.
Choose your own strategy; money and intermediate scores are not separate objectives.

You receive the current board, the latest two public events, and your saved notes.
Use inspect_state for full public deck information or the latest 20 public events.
Use read_rules, read_history, and calculate whenever useful. These read-only tools
do not change the game, and you may use them before taking a game action. The
remaining helper allowance is shown in remaining_budget; at most eight per decision.
After inspect_state, the requested sections appear once at the observation paths
listed in its tool result. Repeated reads do not duplicate these sections in context.

Call a named gameplay tool when ready. Its arguments act on the current observation.
The game executes one action at a time and returns a settled state before the next
action. Available gameplay tools change with the phase. Unknown or invalid calls
do not execute; correct them using the returned feedback. There is no restart,
hidden-state inspection, future information, or automatic substitute move.

memory_update replaces your saved notes for future decisions (up to 4096 characters);
null keeps them unchanged. Context is rebuilt after each game action: only the
current board, bounded public history, and these explicit notes carry forward.
decision_note is optional, may be null, and is not graded.
```

#### Archived named-tools design record

The first Luna trace made 54 action attempts without using rules, history,
arithmetic, or memory. Four requests also exposed avoidable schema friction: two
placed a decision note at the wrong nesting level and two selected a blind that
was no longer current. This generation replaced the nested operation envelope
with named, strict, phase-aware tools; constrained IDs and selection counts to the
current public observation; made rules, history, arithmetic, and state inspection
explicit read-only helpers; and returned structured rejection feedback without
repairing or substituting an action.

The automatic context retained the current public board and two recent events.
Full masked deck information, the latest 20 events, and earlier public history
remained retrievable. Up to eight helpers were allowed per decision and 4,096
characters of explicit agent-authored memory crossed game-action boundaries.
Requests, omitted event IDs, helper results, invalid calls, and action outcomes
remained journaled; inspection could not access seeds, native saves, engine
internals, or future observations.

The first-request reconstruction reduced the recorded median JSON payload from
23,497.5 to 14,889 bytes. The native diagnostic committed 98 actions across 105
responses, including six inspections, before an oversized duplicated inspection
ended it with `REQUIRED_CONTEXT_EXCEEDS_LIMIT`. The follow-up delivered inspected
sections once, constrained current IDs, and reconstructed all 106 contexts within
the existing bound (largest 27,753 bytes). Mocked provider checks, native replay,
direct restoration, and immutable branching passed. These results established
transport and reconstruction behavior, not better play or live Anthropic
compatibility. The retired audit and recorded-context probe scripts were removed
with the interface.

Retired paid-smoke preset `configs/luna-tools-smoke.yaml`:

```yaml
# Native plumbing test; opt in with scripts/smoke_openai.py --allow-paid.
# Official standard prices verified 2026-09-14. No prompt caching or fast tier.
# Shared limits and disabled paid execution are inherited from config.py.
environment:
  stake: WHITE
budgets:
  max_episode_cost_usd: 1
  max_batch_cost_usd: 5
models:
  luna:
    provider: openai
    model: gpt-5.6-luna
    input_usd_per_million: 0.20
    output_usd_per_million: 1.20
    pricing_date: "2026-09-14"
    settings:
      harness_interface: tools_v2
      reasoning_effort: medium
      reasoning_summary: auto
```

### tools_v3 — retired

Last prompt change: `f85b3483da5c59a930307b01a3f2dc244e12439c` (2026-09-15).

```text
Play this Balatro run. Maximize the chance of the ordinary Ante 8 win within
the displayed budgets. Choose your own strategy; money and intermediate scores
are not separate objectives.

The focused view contains the current board, legal actions, resources, visible
blind effects and your saved notes. Card defaults are declared once in presentation. Counter defaults apply only
to cards marked counter_defaults_apply; absent counters otherwise remain unknown. Empty effects and
counters are omitted. All nondefault counters and active effects remain visible.
Hand levels are automatic while playing a hand and available on demand elsewhere.
Recent event text may be shortened; a truncated marker means more text is available.

Load information when needed: inspect_state reads one public section, read_history
browses past events, read_history_detail loads a complete past event, and
read_skill/read_rules load frozen knowledge. Inspection and history detail return
JSON text in UTF-8 byte pages; start at offset 0 and follow next_offset. Rule pages
use next_key. A page is only a fragment until complete is true. calculate supports
restricted arithmetic. Helpers do not advance the game; you may use them before
acting, up to eight per decision as shown by remaining_budget.

Only the latest three helper/error exchanges are kept, fewer when needed to fit
the context budget. retrieval_context lists cleared results and how to reload
them. Clearing context never deletes the journal. Save useful facts, plans and
reference keys in memory_update (up to 4096 characters); null keeps your notes.
After each game action, context is rebuilt and those notes are your only persistent
agent-authored memory. Do not assume earlier tool text is still loaded.

Call one named gameplay tool when ready, using the current observation ID and
visible object IDs. Card order is the displayed order; reorder changes it.
Invalid actions do not execute; use feedback to correct them. There is no restart,
hidden-state inspection, future information or automatic substitute move.
decision_note is optional, may be null, and is not graded.
```

#### Archived focused-context design record

This generation projected a compact current board while preserving active
effects, nondefault counters, concealed-card flags, current resources and action
constraints. Common defaults were declared once. Full public sections, hand
levels outside hand selection, event details, skills, and rules were loaded only
when requested; two recent event previews were visibly truncated at 240
characters when necessary.

State and history detail used lossless UTF-8 byte pages of at most 2,048 bytes.
History lookups were cut off at the model's current observation. The working
request retained the latest three helper/error exchanges, or fewer when needed,
and identified cleared receipts plus their reload operation. Original results
remained in the append-only journal. The 4,096-character explicit memory limit,
eight-helper allowance, provider limits, action limits, and spending ceilings did
not change.

Offline reconstruction covered 99 first requests, all 106 recorded contexts, and
2,544 additional guide reads. The matched median first-request size moved from
18,186 to 16,345 bytes; the largest guide-read reconstruction was 27,858 bytes.
The activation record reported 124 Python tests, Ruff, the Node 22.12 browser
build, three browser tests, repeated seed replay, direct restoration, and an
immutable branch. No paid provider call was made, and the size measurements did
not establish a gameplay improvement. The retired reconstruction audit was
removed with the interface.

Retired paid-smoke preset `configs/luna-focused-smoke.yaml`:

```yaml
# Native plumbing test; opt in with scripts/smoke_openai.py --allow-paid.
# Official standard prices verified 2026-09-14. No prompt caching or fast tier.
# Shared limits and disabled paid execution are inherited from config.py.
environment:
  stake: WHITE
budgets:
  max_episode_cost_usd: 1
  max_batch_cost_usd: 5
models:
  luna:
    provider: openai
    model: gpt-5.6-luna
    input_usd_per_million: 0.20
    output_usd_per_million: 1.20
    pricing_date: "2026-09-14"
    settings:
      harness_interface: tools_v3
      reasoning_effort: medium
      reasoning_summary: auto
```

### tools_v4 — retired

Last prompt change: `f85b3483da5c59a930307b01a3f2dc244e12439c` (2026-09-15).

```text
Play this Balatro run. Maximize the chance of the ordinary Ante 8 win within
the displayed budgets. Choose your own strategy; money and intermediate scores
are not separate objectives.

The focused view contains the current board, legal actions, resources, visible
blind effects and your saved notes. Card defaults are declared once in presentation. Counter defaults apply only
to cards marked counter_defaults_apply; absent counters otherwise remain unknown. Empty effects and
counters are omitted. All nondefault counters and active effects remain visible.
Hand levels are automatic while playing a hand and available on demand elsewhere.
Recent event text may be shortened; a truncated marker means more text is available.

Load information when needed: inspect_state reads one public section, read_history
browses past events, read_history_detail loads a complete past event, and
read_skill/read_rules load frozen knowledge. Inspection and history detail return
JSON text in UTF-8 byte pages; start at offset 0 and follow next_offset. Rule pages
use next_key. A page is only a fragment until complete is true. calculate supports
restricted arithmetic. Helpers do not advance the game; you may use them before
acting, up to eight per decision as shown by remaining_budget.

Only the latest three helper/error exchanges are kept, fewer when needed to fit
the context budget. retrieval_context lists cleared results and how to reload
them. Clearing context never deletes the journal. Save useful facts, plans and
reference keys in memory_update (up to 4096 characters); null keeps your notes.
After each game action, context is rebuilt and those notes are your only persistent
agent-authored memory. Do not assume earlier tool text is still loaded.

Call one named gameplay tool when ready, using the current observation ID and
visible object IDs. Card order is the displayed order; reorder changes it.
Invalid actions do not execute; use feedback to correct them. There is no restart,
hidden-state inspection, future information or automatic substitute move.
decision_note is optional, may be null, and is not graded.

The tool catalog is fixed. Only gameplay tools named in the current observation's available_action_types are permitted now. Use its observation_id, current visible object IDs, and action_constraints for legal selections, counts, targets, and reorder areas. Tools for other phases do not become legal merely because their schemas are present.
```

Retired paid-smoke preset `configs/terra-cache-probe.yaml`:

```yaml
# Recorded public decisions only; does not authorize spending or launch Balatro.
# Shared limits, guide and disabled paid execution are inherited from config.py.
budgets:
  max_provider_calls: 4
  max_transport_attempts: 1
  max_output_tokens_per_call: 4096
  max_episode_cost_usd: 1
  max_batch_cost_usd: 1
models:
  terra-cache:
    provider: openai
    model: gpt-5.6-terra
    input_usd_per_million: 2
    cached_input_usd_per_million: 0.2
    cache_write_input_usd_per_million: 2.5
    output_usd_per_million: 12
    pricing_date: '2026-09-15'
    settings:
      reasoning_effort: medium
      reasoning_summary: auto
      harness_interface: tools_v4
```

### tools_v5 — retired

Last prompt change: `d908283dc525d4120330cb85c20d624cb4c8d323` (2026-09-16).

```text
Play this Balatro run. Maximize the chance of the ordinary Ante 8 win within
the displayed budgets. Choose your own strategy; money and intermediate scores
are not separate objectives.

The focused view contains the current board, legal actions, resources, visible
blind effects and your saved notes. Card defaults are declared once in presentation. Counter defaults apply only
to cards marked counter_defaults_apply; absent counters otherwise remain unknown. Empty effects and
counters are omitted. All nondefault counters and active effects remain visible.
Hand levels are automatic while playing a hand and available on demand elsewhere.
Recent event text may be shortened; a truncated marker means more text is available.

Load information when needed: inspect_state reads one public section, read_history
browses past events, read_history_detail loads a complete past event, and
read_skill/read_rules load frozen knowledge. Inspection and history detail return
JSON text in UTF-8 byte pages; start at offset 0 and follow next_offset. Rule pages
use next_key. A page is only a fragment until complete is true. calculate supports
restricted arithmetic. Helpers do not advance the game; you may use them before
acting, up to eight per decision as shown by remaining_budget.

Only the latest three helper or error results stay loaded, fewer when needed to
fit the context budget. retrieval_context lists cleared results and how to reload
them. Provider protocol blocks may remain around a cleared-result receipt so the
same decision can continue safely; the old result itself is no longer loaded.
Clearing context never deletes the journal. Save useful facts, plans and reference
keys in memory_update (up to 4096 characters); null keeps your notes. After each
game action, context is rebuilt and those notes are your only persistent
agent-authored memory. Do not assume earlier tool text is still loaded.

Call one named gameplay tool when ready, using the current observation ID and
visible object IDs. Card order is the displayed order; reorder changes it.
Invalid actions do not execute; use the specific feedback to correct them. There
is no restart, hidden-state inspection, future information or automatic substitute
move. decision_note is optional, may be null, and is not graded.

The tool catalog is fixed. Only gameplay tools named in the current observation's
available_action_types are permitted now. Use its observation_id, current visible
object IDs, and action_constraints for legal selections, counts, targets, and
reorder areas. Tools for other phases do not become legal merely because their
schemas are present.

Use current_costs from the current observation for transaction prices. Item
descriptions explain effects; they do not establish whether a limited-use benefit
remains available. Quotes refresh after every settled action, including pack
returns. A null price or remaining-use count is unknown, not zero.
cash_cost is the upfront quote; recorded rental obligations are separate.
Affordability does not imply purchase eligibility. Mode checks marked
requires_targets need a valid target selection before execution.
last_action.transaction separates the quoted charge from cash before/after.
An unobserved actual charge remains null; net cash change can include other effects.

<!-- BEGIN ALWAYS-LOADED.md -->
# Mechanics to retain across decisions

These are ordinary defaults. Current public effects can modify or
override them.

- Ordinary interest pays $1 per full $5 of eligible cash at settlement,
  capped at $5. Eligible balances below $5 earn no ordinary interest.
  Active deck effects, vouchers, and other public effects can change this.
- Ordinary unused hands pay $1 each at settlement.
- Borrowing capacity permits spending below $0; it is not additional
  cash. Money received while your balance is negative first reduces
  that negative balance.
- Score beyond the current blind's target does not carry forward.
- Only scoring cards normally add card chips and trigger "when scored"
  effects. In Three of a Kind A-A-A-K-Q, only the Aces score; the added
  King and Queen contribute neither.
- Money, deck changes, Jokers, and hand upgrades persist across rounds,
  subject to their effects.
- Skipping a blind forgoes its normal played-round settlement and shop;
  the displayed skip tag provides its own reward.
<!-- END ALWAYS-LOADED.md -->
```

#### Archived provider-continuation design record

This generation treated all helper calls before one game action as a single
decision. OpenAI requests remained stateless (`store: false`) while returning
complete response output items, including encrypted reasoning state, ahead of
matching `function_call_output` items. Anthropic requests returned the complete
assistant content array—including thinking, redacted-thinking, text, and tool-use
blocks—followed immediately by linked tool results. A committed game action reset
the provider-native continuation; only public history and bounded explicit memory
crossed that boundary.

Both providers received one fixed strict tool catalog with local phase
availability checks and automatic tool choice. Feedback distinguished no call,
multiple calls, unavailable tools, invalid JSON, schema failures, incomplete or
context-limited responses, refusals, and other unsafe statuses. Every call ID in
a multi-call response received a linked error result. Upstream error text was not
copied into feedback.

The latest three helper/error results stayed loaded. Cleared results left a small
reload receipt while required provider protocol shells stayed intact; if those
shells could not fit, construction failed explicitly. Public exports removed
encrypted or signed opaque provider material and retained an omission marker.
Offline tests covered exact round trips for both providers, continuation reset,
context clearing, response classification, cache accounting, and export
sanitization. They used mocked transports and synthetic mechanics and therefore
did not establish live billing, gameplay quality, or native fidelity.

### tools_v6 — retired

Last prompt change: `59971ed704879a9ed07d04a8e932d7941a0afa24` (2026-09-17).

```text
Play this Balatro run. Maximize the chance of the ordinary Ante 8 win within
the displayed budgets. Choose your own strategy; money and intermediate scores
are not separate objectives.

The focused view contains the current board, legal actions, resources, visible
blind effects and your saved notes. Card defaults are declared once in presentation. Counter defaults apply only
to cards marked counter_defaults_apply; absent counters otherwise remain unknown. Empty effects and
counters are omitted. All nondefault counters and active effects remain visible.
Hand levels are automatic while playing a hand and available on demand elsewhere.
Recent event text may be shortened; a truncated marker means more text is available.

Load information when needed: inspect_state reads one public section, read_history
browses past events, read_history_detail loads a complete past event, and
read_skill/read_rules load frozen knowledge. Inspection and history detail return
JSON text in UTF-8 byte pages; start at offset 0 and follow next_offset. Rule pages
use next_key. A page is only a fragment until complete is true. calculate supports
restricted arithmetic. Helpers do not advance the game; you may use them before
acting, up to the per-decision allowance shown by remaining_budget.

Only the latest three helper or error results stay loaded, fewer when needed to
fit the context budget. retrieval_context lists cleared results and how to reload
them. Provider protocol blocks may remain around a cleared-result receipt so the
same decision can continue safely; the old result itself is no longer loaded.
Clearing context never deletes the journal. Your run_notebook is automatically
included in every request, including between helper calls. You may save useful
run-specific observations, calculations, plans and uncertainties with
set_run_note(key,text), or delete an entry with delete_run_note(key). Keys are
yours to choose (1-64 characters, no control characters). The total Unicode
character count of keys plus text is limited by run_notebook.character_limit.
Oversized edits leave all existing notes unchanged. Edits consume a helper call
but do not advance the game. Current observations remain authoritative; saved
notes are your own records, not verified game facts. Note-taking is optional.
After each game action, context is rebuilt; your notebook is your only persistent
agent-authored memory. Gameplay actions do not accept memory_update.
Do not assume earlier tool text is still loaded.

last_action automatically reports your latest gameplay action's observed changes.
retrieve_action_result retrieves a committed action and its receipt by decision_id;
null selects the latest. Use section before/after for the recorded public conditions.
A returned episode_id identifies inherited actions; historical handles are not
current action targets. Follow next_offset as byte_offset for complete JSON.
The recorded_decision_note is your original note, not a verified prediction.
State changes are not a causal scoring breakdown; a null hand_score is unknown.
Helpers and note writes never replace the last gameplay action.

permitted_tools lists the tools permitted on this request. When no helpers remain,
choose a permitted gameplay action or abort_run. Prohibited helper requests receive
feedback and count toward the bounded invalid-response limit. The harness never
substitutes a gameplay action.

Call one named gameplay tool when ready, using the current observation ID and
visible object IDs. Card order is the displayed order; reorder changes it.
Invalid actions do not execute; use the specific feedback to correct them. There
is no restart, hidden-state inspection, future information or automatic substitute
move. decision_note is optional, may be null, and is not graded.

The tool catalog is fixed. Only tools in permitted_tools may be used. Gameplay
tools must also be named in the current observation's available_action_types.
Use its observation_id, current visible
object IDs, and action_constraints for legal selections, counts, targets, and
reorder areas. Tools for other phases do not become legal merely because their
schemas are present.

Use current_costs from the current observation for transaction prices. Item
descriptions explain effects; they do not establish whether a limited-use benefit
remains available. Quotes refresh after every settled action, including pack
returns. A null price or remaining-use count is unknown, not zero.
cash_cost is the upfront quote; recorded rental obligations are separate.
Affordability does not imply purchase eligibility. Mode checks marked
requires_targets need a valid target selection before execution.
last_action.transaction separates the quoted charge from cash before/after.
An unobserved actual charge remains null; net cash change can include other effects.

<!-- BEGIN ALWAYS-LOADED.md -->
# Mechanics to retain across decisions

These are ordinary defaults. Current public effects can modify or
override them.

- Ordinary interest pays $1 per full $5 of eligible cash at settlement,
  capped at $5. Eligible balances below $5 earn no ordinary interest.
  Active deck effects, vouchers, and other public effects can change this.
- Ordinary unused hands pay $1 each at settlement.
- Borrowing capacity permits spending below $0; it is not additional
  cash. Money received while your balance is negative first reduces
  that negative balance.
- Score beyond the current blind's target does not carry forward.
- Only scoring cards normally add card chips and trigger "when scored"
  effects. In Three of a Kind A-A-A-K-Q, only the Aces score; the added
  King and Queen contribute neither.
- Money, deck changes, Jokers, and hand upgrades persist across rounds,
  subject to their effects.
- Skipping a blind forgoes its normal played-round settlement and shop;
  the displayed skip tag provides its own reward.
<!-- END ALWAYS-LOADED.md -->
```

#### Archived run-notebook design and deployment record

This generation replaced whole-string memory with optional keyed notebook edits.
Keys contained 1–64 Unicode characters without ASCII controls, and the combined
key/text content retained the existing 4,096-character allowance. Accepted edits
were journaled with predecessor and new revisions plus a content hash; oversized
edits were atomic failures. The notebook was delivered on every request, remained
separate from helper-retention pruning, and was explicitly described as
agent-authored rather than authoritative game state.

`retrieve_action_result` paged the public receipt or before/after observation for
a committed action. Episode and decision identifiers disambiguated inherited
history, while helpers, note edits, rejected calls, and aborts did not become the
latest gameplay action. The retrieval surface exposed no seed, hidden draw order,
engine state, provider-private continuation, or invented score breakdown.

The per-decision helper allowance covered reads, arithmetic, and note edits. At
zero, only current game actions and abort remained permitted; repeated extra
helper requests ended as `AGENT_PROTOCOL_FAILURE` rather than receiving a
substitute action. Checkpoints stored the pre-decision notebook, branches inherited
only events before their boundary, and prospective review withheld note edits
until action reveal.

The 2026-09-17 offline gate reported 394 Python tests, 18 browser tests, Ruff,
TypeScript, diff checks, and a production build, with nine native gates skipped.
A subsequent unpaid deployment used 12 planned native process launches covering
profile stability, seed-prefix replay, direct checkpoint restoration, branching,
settlement evidence, doctor, and browser review. It made no paid provider request
and did not establish gameplay or cost improvement. The former sync option and
deployment instructions for selecting this retired interface were removed.

### tools_v7 — retired

V7 used `configs/prompts/harness.txt`; its 2026-09-20 source is preserved at
`5ca5f6e` (PR #34). Existing runs keep their frozen template and protocol.

### tools_v8 — retired

V8 runs recorded before the immutable-transcript provider runtimes keep their
frozen template and protocol; they need their retained executor.

### tools_v8.5 — current

The authoritative current prompt is [`configs/prompts/harness.txt`](configs/prompts/harness.txt).
It uses integer references, co-located current offer quotes and an exact duplicate
receipt reference. Placeholders are resolved from the frozen episode configuration;
a rendered historical snapshot must not be presented as the current template.
Retired prompt text above is preserved unchanged.
