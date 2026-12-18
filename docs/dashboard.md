# Dashboard

The dashboard is a typed browser client over a Python gateway. `web/src/api`
owns the HTTP boundary, screen components own views, and `App.tsx` only
coordinates navigation, tokens, polling, and screen state. The server owns
privacy projection and decision export; the client only triggers a download.

## Surface boundary

The factory defaults `Config.workbench_enabled` to false; `bh review --workbench`
explicitly enables it. The ordinary
dashboard always mounts the run library, live status, decision exploration,
cost/model-budget settings, batches, reports, and cheap append-only
retrospective annotations under the `/api/explore...` and core namespaces.
These surfaces remain usable when the flag is off; workbench-only routes are
registered separately, including budget-continuation and restore admission. There are 30
mounted routes flag-off, 51 flag-on, and 21 workbench-only routes. Twelve of the
flag-off routes are not GET routes.

The workbench owns staged reveal/review, branching and comparison, human
takeover, budget continuation, and verification. Its `/api/review*`,
`/api/branches*`, `/api/operator/human`, `/api/operator/episodes/{eid}/continue-budget`,
`/api/operator/episodes/{eid}/restore`,
and `/api/verify` routes are absent and
return 404 when the flag is off. Workbench controls and screens are hidden in
that mode; exploration and annotation are not. DevTrace is a development
surface under Decision Explorer, not a separate navigation root.

## View-only mode

`bh review --view-only` serves the dashboard for a reader who must not act. It
does not mount the routes that start a run (`POST /api/runs`), stop the worker
(`POST /api/stop`), save settings (`PUT /api/settings`), make a seed panel or plan,
run or export a batch (`POST /api/panels`, `POST /api/batches`,
`POST /api/batches/{id}/run`, `POST /api/batches/{id}/export`), or write an
annotation (`POST /api/explore/annotations`). Each answers 404 or 405.
The optional `--cloud-launch` flag enables the [launch routes](#start-games).
Combining `--view-only` with `--workbench` is refused at
startup with `VIEW_ONLY_EXCLUDES_WORKBENCH`.

`/api/bootstrap` reports `view_only`, and the browser reads it as it reads the
workbench flag. It hides Start a run, Stop worker, batch planning, running and
export, every settings save and Annotate, and it drops the Models & budgets tab
because every control there saves settings. Browsing runs, the explorer, batch
reports, live worker status and the Cloud Workers view still work.

View-only describes what the operator can do. It does not make the disk read-only.
The server still writes its own bookkeeping to the data directory: the store's
index at startup, exposure records when a run is revealed, explorer sessions and
generated batch reports. Nothing the mode mounts builds a model or cloud provider
client, reads the cloud token, starts a game or spends; the bootstrap still
reports only whether each model key exists, never its value. With launches on, two
routes file requests for the launcher, which acts on one only with the owner's
passkey. A separately signed stop closes the benchmark queue to new starts.

The mode carries no authentication of its own. The bootstrap hands out the
operator token, so anyone who can reach the URL can read everything it serves.
The only boundary is network reach, which is why the supported bind is loopback
behind a tailnet-only proxy. `bh --data-dir DIR review` serves DIR; the review
command's own `--data-dir` still works and takes precedence.

## Batch reports

A batch report's heading names its batch the way the batch list does: "Batch" and the
first 10 characters of its ID. The full ID stays in the JSON under **Full accounting
and paired comparisons**. A key under the table explains each outcome code the table
shows, once and in alphabetical order, and says whether that outcome is valid: a valid
outcome counts in the denominator as a non-game ending. A code the dashboard has no
description for shows "No description" rather than a blank.

The table groups two columns under **Ended outside the game**. **Per valid slot**
counts each slot whose valid outcome was not a win or a game loss, and **Per attempt**
counts every finished attempt that was not a win or a game loss, including valid
non-game endings and failures that were retried.

## Cloud Workers

To compare Claude and GPT, enable the [benchmark presets](cloud-runner.md#benchmark-queues).
Choose a **Model**, **Version** and **Reasoning** level. Use **Add agent** for
another model, version or effort. Each row plays the same private seeds once.
Use **Workers** to pick how many machines share the games. Each worker takes
another game as soon as it finishes its current one.

The Cloud Workers tab shows the report `bh cloud status` prints, from the same
function, so the page works out nothing itself. Serve the dashboard with the
controller's own data directory and settings file, the `--data-dir` and
`--cloud-config` its `bh cloud` commands use:
`bh --data-dir DIR review --cloud-config FILE` then shows what
`bh cloud status --data-dir DIR --cloud-config FILE` prints.
`GET /api/cloud/status` needs the operator token, reads the cloud records under the
data directory and that settings file on every request, so an edited file shows on
the next read, and keeps nothing between requests. It takes no lock and creates no
directory or lock file.

The screen shows, from the top: each active alert with its message and the time it
started; whether launches are allowed and every refusal code; the budget total,
the remainder and the worst case per run; when the inventory was last read and
whether that read was complete; and each run with its ID, state, creation time,
worker deadline, result (its game's, or else its teardown reason), cost, reservation
and settled amount. With
launches on, the Start games panel follows the alerts. The Launches section shows the
ledger's ID, its first 8 characters, or why it has none, in plain words; without
launches it says that launches from the dashboard are off. A run's
cost is the launch gate's own estimate ([Budget](cloud-runner.md#budget)).
The costs add up to the budget total less the remainder. Times are absolute UTC.
The server states when it read the records, and the screen refreshes every five
seconds.

With nothing recorded the screen says so, and still shows launches, alerts and the
budget. Served without `--cloud-config`, the route answers 503 with
`CLOUD_SETTINGS_UNBOUND`: it never falls back to `configs/cloud.yaml`, whose budget,
price and run hours belong to no particular controller. A record that cannot be read
answers 503 with `CLOUD_LEDGER_UNREADABLE`, and a missing or invalid settings file
answers 503 with `CLOUD_SETTINGS_INVALID`. The screen shows the code in place of the
report; it never shows an empty list.

## Study

### Benchmark scores

Open **Study & scores** from the navigation or follow **View benchmark scores**
in **Cloud Workers**. Before the first queue launch, the chart uses the
selected published study. With no results yet, the page links back to the
launcher and shows an empty chart.

For a published study, each point uses the report's win rate on covered
games and mean cost per covered game, including model and worker charges.
A condition needs a measured cost for every covered game to appear on the
chart. The chart ranks conditions only when they cover the same slots.

Queue results also appear in **Batches & reports**. When there are multiple
launches, **Study & scores** opens with **All results**. Each model and
effort has a row showing wins over scored games, mean ante, median play time
and measured spend. Partial runs show their coverage. Select the model to
open its scorecard, including any held charges and harness revisions.

**Model breakdown** compares launches on a verified set of games and stake.
For multiple models with shared depth measurements, the frontier opens on
mean ante. Switch to win rate or use **Compare models** to narrow the chart.
**Compare by position** uses the same series numbers to show ante reached or
a win at each position. Unverified launches remain visible separately.
Shared games do not imply identical harnesses or configurations.

In **Benchmark scores** you can switch between the published study and the available launches.
Choose a launch by queue and time. Each preset, model and reasoning level has
its own win rate, counts and mean ante, rounds and actions. **Wins on shared
seeds** compares only positions with a scored result from every selected agent.
The dashboard refreshes automatically and needs no published study report.

Win rate divides wins by scored games. A game must have an eligible native
import matching its private seed and agent settings, plus the required coverage
marker for a study policy. Agent aborts, protocol failures and exhausted budgets
count as non-wins. Pending games, missing or unverified evidence, assisted runs
and synthetic tests do not enter the denominator. Each mean uses only scored
games with that measurement. A benchmark worker can start its next game
while the controller checks the last one. **Cloud Workers** refreshes every
five seconds and **Study & scores** every ten. Games marked **Verifying**
stay out of scores until the checks pass. A worker's last game waits for that
worker's verified shutdown. A final pass catches pending imports at idle.

The **Pareto front** compares agents within the selected launch on those same
shared seeds. Each point shows mean model cost per game and win rate. Combined
panels also offer mean ante on positions where every series has known depth.
Mean ante is selected first when every win count is zero. The chart draws
steps only when the best observed result improves at another price. An agent
is dominated if another costs no more and performs at least as well, with a strict
improvement in at least one measure. Exact ties share a marker. Select a
marker or an agent in the key to highlight the match.

The launcher, worker history, chart, score cards and study reports use a
consistent hue for each family. Claude Fable is coral, Opus violet, Sonnet
cyan and Haiku lime. GPT Luna is blue, Sol amber, Terra green and Astra pink.
Circle fill rises with effort from empty at None to full at Max. Stripes
indicate an unrecorded effort. Heuristics use gray. An outer ring marks
the Pareto front. Tied agents share a marker split between their colors
and each has an effort indicator in the key. If a nearby marker would
cover a point, a dotted line leads back to its measured coordinates.

One measured result appears as a single point. A queue comparison needs
two agents with settled costs on all shared games. It omits agents with
missing or unsettled costs. A heuristic incurs zero model cost.
Queue charts keep worker charges separate.

The score cards price scored games. The full bill, including failed
attempts, stays in Cloud Workers. The controller can also
[publish a comparison](cloud-runner.md#comparing-completed-runs) across
matched launches and a previous study. The summary table compares wins,
depth, play time and measured model spend in effort order. A **Historical
comparison** identifies differences in the recorded protocols. Each column
retains its own game results and revision labels. Worker costs stay
with their launches. `GET /api/cloud/scores` returns aggregate and per-position
results without game, worker or seed identifiers.

### Published studies

**Study & scores** also shows a study plan's progress as the official reporter counts it.
`bh results view PLAN_ID --every SECONDS --cloud-config FILE` builds the same
report `bh results report` builds, from the controller's settings and private
root, and publishes one envelope, `results/PLAN_ID/study.json` in the data
directory, mode 0600. The writer and the dashboard run as the same user, so the
dashboard can read it and no other account can. A timer runs it every SECONDS; the number is recorded so
the page can say when the view is stale. The envelope holds a typed projection
(each condition's covered, wins, win range, slot-state counts, costs, categories
and the ante and rounds histograms, each copied from the report's own condition
object; each slot by label, deck, replicate and state, with its attempts by
ordinal, category, ante, rounds and cost) and a crosswalk from each attempt's slot
key, condition, label, replicate and ordinal, to its run ID. Only a plan with a
study policy has a view. Attempts that can't be placed count once for the plan,
under no condition. The envelope is replaced by one rename. A write that fails
before the rename leaves the old envelope whole. If the folder sync after the
rename fails, the new envelope is in place and whole but a power loss may undo
it; the command refuses with `RESULTS_VIEW_NOT_SYNCED`, and the next run
writes it again.

The page groups the conditions under the model the plan names for them and the
reasoning effort their config proves at its harness commit, as the report reads
it; a config that can't prove it reads `unknown`, and the model and effort show
as the config writes them. Each group and each condition charts the spend of
the attempts matched to it, surplus included; this is not all of the study's
operating spend. Of the measured attempts it shows the minimum, median, mean
and maximum spend per priced attempt, the spread as a standard deviation, the
model and infrastructure parts, and model spend per committed action over the
measured attempts that recorded their actions. A priced attempt need not be a
played game: one that settled without starting is priced too. A group's
figures are over all its conditions' attempts pooled. Unmeasured attempts are
counted beside the priced ones and never priced. The
measured attempt spend is labeled for what it sums, never beside the ordinary
attempt count. Envelopes from before these charts read as another version until
the writer's next run replaces them.

`GET /api/study` lists the plans with a view, newest first, and
`GET /api/study/{plan_id}` returns one. Both need the operator token, so anyone
the tailnet dashboard admits can read them: the bootstrap route hands out the
token, and the tab promises no operator-only privacy. Each response is built from
typed models naming every field it may hold: no run, game or worker ID, no reason,
evidence or status text and no path, on success or error. The dashboard never
opens the private root; the crosswalk's run IDs only join each attempt to its
ledger record for live fields: the run's state, the worker's stage, state,
actions, beats and stage start, model spend against the per-game cap, and the
infrastructure estimate. Live fields never add a row or change a count, and a
placed run the ledger no longer holds shows live status as unavailable. A missing
envelope answers 404 `STUDY_VIEW_MISSING`; a malformed, other-version, other-plan,
linked or non-file one answers 503 with its own code, and the screen shows the
code in place of the page. The screen refreshes every ten seconds.

Limits:

- The tab shows the reporter's base count. A replay is never promoted over the
  attempt it replays; a signed-off supplement may differ.
- Slot states and counts lag by up to the timer's cadence. The page shows when
  they were computed and, separately, when live fields were read, and marks the
  view stale past twice the cadence.
- Outcome, ante and rounds appear only after a game's import. The worker's
  status carries no live ante.

## Start games

### Run a benchmark

On **Cloud Workers**, select a [configured seed queue](cloud-runner.md#benchmark-queues).
For a full study, choose **Full · 40 seeds**. Two agents on Full play 80 games
between them, even if you select just four workers. The worker count must fit
both the number of games and the controller limit.

Under **Model budget**, choose **Whole run** and enter a **Run cap (USD)**
to share one amount across every agent, game and worker. For example, a $12
run cap for two agents on Full covers up to $12 in total model charges across
80 planned games. Games can use different amounts. The run can finish early
when the next request would exceed the remaining budget.

**Per game** keeps each preset's individual limit. Expand **Model cap** to
check that the combined reservation fits your own ceiling. Infrastructure is
estimated separately in both modes. Click **Start benchmark** and confirm
the plan with your passkey. The controller can generate and keep the private
queue with `generate: true`. Keep the tab open to watch progress or return
later for [benchmark scores](#benchmark-scores).

Each agent shows wins, losses, measured cost and active workers. For a running game
the last progress time reflects an advance in committed actions or heartbeats.
**Game records** shows the seed position, agent, worker, start time, outcome,
model calls, cost and import status for every entry. Seed values stay private.
**Stop after current games** asks for a separate passkey confirmation. It blocks
new starts and allows games already committed to run to finish. Remaining games
are marked as skipped when the workers close.

The server quotes selections at `POST /api/cloud/launch/benchmark` and uses the
same start and confirm routes as ordinary games. A stop uses a challenge from
`GET /api/cloud/launch/stop/{request_id}` and a signed `POST /api/cloud/launch/stop`.

### Start games without a seed queue

`bh review --view-only --cloud-config FILE --public-origin ORIGIN --cloud-launch`
adds launch controls to the Cloud Workers tab and enables the following routes.
`GET /api/cloud/launch/preview`, `GET /api/cloud/launch/requests/{request_id}`,
`POST /api/cloud/launch/start` and `POST /api/cloud/launch/confirm`. Launches need
view-only, the controller's settings file and the exact HTTPS origin the owner's
passkey is bound to, written as a browser sends it. If one is missing, the server
refuses to start with `CLOUD_LAUNCH_NEEDS_VIEW_ONLY`,
`CLOUD_LAUNCH_NEEDS_CLOUD_CONFIG` or `CLOUD_LAUNCH_NEEDS_PUBLIC_ORIGIN`.

1. **Pick.** A preset and a number of games, from 1 up to the slot limit, which is
   `max_concurrent_workers`; a larger count is refused before any run ID is expanded.
   With several presets none is chosen for the owner. The count starts at 1 and
   changes only when the owner changes it. A count that can't launch now is
   disabled, with the controller's reasons in plain words and, for money, the
   shortfall.
2. **Preview.** Infrastructure and model spend, apart. Infrastructure covers the
   region, size, hourly rate, maximum hours, worker hours, the reservation per game and for the
   batch, and the budget left after; model spend covers the agent and its cap per
   game and for the batch. Any refusal for the count is listed, and the panel says
   what only the launcher checks: the provider preflight, its checkout, the bundle,
   the certificate and the model key.
3. **Start N games.** The dashboard files one request; within a few seconds the
   launcher answers with its exact terms. A card shows the game count, the run IDs,
   the infrastructure reservation, the model cap, the preset and model, the harness
   commit, the bundle and certificate, a short plan code and the expiry time. Under
   the reservation it reads: "Estimate, not a cap: a Droplet bills until it's
   deleted, and a game's deadline doesn't delete it."
4. **Confirm with your passkey.** The phone shows its own passkey sheet, which names
   only the site, so the terms are on the card, and asks for user verification. The
   dashboard checks the answer as the launcher will, and files it once.
5. **After.** The panel follows the request: confirming, launched with each run's
   outcome, admitted with provider calls off, refused with the reasons in plain
   words, refused with a run's cleanup still unverified, interrupted, or needing
   reconciliation when a batch was left running while provider calls are off. A
   refusal whose cleanup is unverified, as after a create that may have made a
   Droplet, says that no game started and a worker may exist until its cleanup is
   verified. The panel keeps following it and offers Start again only once it's
   final; until then every new start is refused `CLOUD_LAUNCH_BUSY`. Once a request
   is final the panel no longer shows a reconciliation as needed, though the record
   keeps the note. Once it's final and the unknown create it owned has been torn
   down, `CREATE_UNRESOLVED` reads as a create whose outcome was unknown at first and
   whose cleanup has since been verified. The runs appear in the list as they do
   today.

Dismissing the passkey sheet files nothing: the panel says nothing started, and the
owner can confirm again until the expiry. If the confirmation expires or a term
changes, the panel drops the card and shows a new preview, which needs a new start
and a new confirmation. The browser keeps the request ID through a refresh. A retry
after a lost answer shows the same request, never a second one: the server answers a
request ID it already holds with that request, and refuses it with other terms
(`CLOUD_LAUNCH_REQUEST_REUSED`).

The routes never read a key, never build a provider client and never authorize a
launch; the operator token only reads and files. Start checks, in order, for a
request with the same ID, then for a launch already in flight (`CLOUD_LAUNCH_BUSY`:
a live run, a taken request not yet resolved, an item still waiting for the launcher,
or 4 open challenges), then the plan, rebuilt from the settings file and the ledger.
A different plan answers `CLOUD_LAUNCH_PLAN_CHANGED` with a new preview, and a
refusal for the count answers its codes; neither writes anything. The answer says
filed only once the item and the inbox are synced, and `CLOUD_LAUNCH_NOT_FILED`
otherwise. The launcher, the enrollment ceremony and what a confirmation checks are
described in the [cloud runner guide](cloud-runner.md#launches-from-the-dashboard).
What this guards against, and what it doesn't, is under
[Dashboard launches](cloud-runner.md#dashboard-launches) in its Limits, with what
the reservation does and doesn't cover.

## Runtime and safety

The gateway is assembled from route modules, shared middleware, and a factory.
The CLI accepts only `--host 127.0.0.1` or `--host localhost`; the backend stays
on loopback behind Tailscale Serve. `--public-origin` names that exact trusted
Tailscale HTTPS origin. Credentials belong in the backend
environment, never browser settings. Private run directories, raw observations,
seeds, saves, provider requests, and reviewer identity are not browser data.
The trusted public origin must be HTTPS on a `.ts.net` hostname.

The server projects exact public schemas for JSON and JSONL exports and scans
them before writing. A browser cannot reconstruct an export from detail records.
Decision downloads use GET `/api/explore/export/{format}` or its workbench
`/api/review/export/{format}` counterpart; no client-supplied ledger is accepted.
Decision ledgers and `bh summarize` contain only the selected episode's actions,
with `action_accounting` separating own, verified inherited, and total commits.
Runner terminal counts include ancestry; crash recovery and pre-start failures
count only their own journal, identified by `terminal_count_scope`. Decision IDs
and stored summaries remain unchanged; parent rows are never silently duplicated.
If execution has started but the runner cannot write its terminal, the service
records `EXECUTION_TERMINAL_INCOMPLETE`. Decision exports refuse that same code
before review exposure: fallback zeroes are not reconstructed accounting totals.
An unclassified exception, before or during play, ends as `INFRASTRUCTURE_FAILURE`
with the reason `HARNESS_UNEXPECTED_ERROR`; its class and stack stay in the private
failure diagnostic.
A download reads the current server snapshot, which may be newer than the last
browser poll; its source journal head identifies the exported snapshot.
Action labels come from the single packaged `review/action_descriptors.json`,
also imported by TypeScript. Route names and accessible labels are versioned UI
contracts; changes require matching browser coverage.
Unknown edition text is escaped and never used as a CSS class. Explorer decision
numbers, annotation controls, branch provenance and workbench trajectories start
at 1. API and journal IDs remain zero-based; no historical records are renumbered.

## Finding and navigating runs

The library starts in **Blinded review**. **Operator details** explicitly reveals
model identity and outcomes and records exposure before returning those fields.
It covers the runs listed when it was chosen: the request names those runs, and
the server reveals and records exposure for no others. If the list changes, the
library returns to Blinded review, and choosing Operator details again reveals
the new list.
Search/filter by model, effort text, harness text, deck/stake, status and evidence;
hide test/fixture records, sort, and page through continuation families. Each
continuation keeps its own Explore, Review and comparison actions. Select two
records for a descriptive comparison; missing metadata remains unknown, and
independent outcomes do not establish causal effects.

Run/decision navigation has meaningful browser Back/Forward entries. Tabs retain
the selected decision, filters, scroll and in-memory drafts. Empty inspector tabs
link back to the library. **Go to decision** is an exact one-based jump, separate
from text search. Phone deep links open the requested detail. Unsaved assessments
are guarded before replacing their editor/run and are not silently retargeted by
history navigation. Seed drafts remain only in memory, never local storage.

**Start a run** jumps to a preserved launch draft. A fresh install has no provider
model, so the run screen says so and links to Model connection & pricing, where
choosing a preset, checking its pricing date and saving adds the first one.
The confirmation summary shows
model/effort, real versus synthetic mode, deck/stake and both effective dollar
ceilings. Per-run model settings are validated against the configured model and
applied to a copy; only **Save model defaults** writes persistent defaults. A launch
names the exact configured entry shown and its revision; if that entry changed after
it was shown, the launch is refused, the picker refreshes, and nothing starts. The
browser binds a revision to every model selection it displays. Only the heuristic,
random-legal and human baselines launch without one. A selection that is neither a
displayed model nor a baseline (for example, a model removed after it was chosen) is
cleared and refetched, and the operator must choose again; nothing is sent. A shown
model whose revision is absent or empty is refreshed instead of launched. A refreshed
catalog is installed only if its model collection is an object with a revision for
every model; an empty collection is valid and leaves only the baselines, and a null,
array or other malformed collection shows an error and keeps the previous catalog. The
server checks one copy of the configuration for the whole launch. A configured model
alias may not use a built-in player name (`heuristic`, `random_legal`, `human`):
settings refuse it with `RESERVED_MODEL_ALIAS`, the picker does not offer it and shows
a configuration error, and the server refuses a launch that names one with model
fields or resolves a canonical key to one. An older configuration that already holds
such an alias is repaired under **Models & budgets**, in **Reserved model
aliases**: each row records a decision, Rename to a new key or Remove, and sends
nothing. **Repair aliases** is enabled once every listed alias has a decision and
repairs them all in one settings save, since the server refuses any save that still
carries a reserved alias. New names are checked before any request (not empty, no
surrounding spaces, not a built-in name, all different). After a fresh read of the
configuration and before the settings PUT, the repair stops if the set of reserved
aliases has changed or a new name is already configured. Otherwise it saves the latest
models without any reserved key, each renamed record unchanged under its new key, and
the latest budgets and skills. Repeated clicks while a repair is in flight send nothing. Nothing is migrated
automatically, and recorded runs keep their configuration. `POST /api/runs`
accepts a launch without `model_revision` only for clients that display no catalog,
such as the CLI and scripts; they get exactly the named configured entry. A new
run stays in the library until opened, so launching exposes nothing beyond it; a
continuation opens its explorer. Worker status is explicitly revealed, like
Operator details: choosing it freezes the runs listed then, and the server shows
and records exposure for no others. If the list changes (for example, after a
launch), watching stops, and choosing it again watches the new list. Running
state, the active episode and the worker error need no run list; they carry no
run's model identity and record no exposure, though the error can name a
configuration problem found before a run started, such as
`CLAUDE_LONG_CONTEXT_PRICING_NOT_CONFIGURED`. Active/recent cards open runs. Stop stays enabled without worker status: stopping
while idle is harmless, records no exposure, and every launch clears it.

Deck and **Stake (difficulty)** are independent selectors covering the 15 standard
decks and eight cumulative stakes. They start from the configured defaults, stay
in the in-memory draft across tabs, and are frozen into the new run without
changing saved defaults or earlier runs. Stake is not a choice of Small, Big, or
Boss Blind; the native game still determines and progresses through those blinds.
The API accepts validated `deck` and `stake` fields. Legacy `pilot`/`smoke` preset
requests remain supported but cannot be mixed with explicit choices. Synthetic
mode remains a plumbing fixture, not a simulation of the selected deck's rules.
New runs also freeze the selected names into the model's stable rules prefix.
Restore and branching preserve the original prefix, including its absence on
legacy runs; see the [model context contract](harness.md#what-the-model-receives).
Ordinary native launch preflight requires a matching capability certificate for the
selected pair before creating a run. Every standard pair is admitted under a valid
[certificate](evidence.md#standard-deck-and-stake-coverage);
the dropdown does not bypass spending consent.

The ordinary explorer includes unfinished requests and links to a failed final
attempt. Spend remains first; exports, legends and debugging are secondary.
Ordinary detail requests use `technical=false`, retaining boards and returned
reasoning summaries without heavy request/helper bodies. **Exact public decision
records** fetches those records only when opened. The legacy detail response and
download schemas remain unchanged.

Explorer reads reuse hash-verified journal snapshots while device, inode, size,
mtime and ctime are unchanged. This separate cache admits journals up to 96 MiB,
retains at most four snapshots and 32 MiB of compressed data total, and falls back to normal
verified reads above those bounds. Each snapshot includes an ordinary display
projection so board navigation does not decode heavy technical bodies. Accounting,
exports and exact records still use the full verified data. Cached results are decoded afresh so a caller
cannot mutate later reads. Library harness labels use a bounded, hash-checked
genesis reference and frozen protocol bundle; this is display provenance, not
certification of the rest of the journal. Missing historical metadata stays unknown.

For a repeatable read-only browser check against an isolated server/store, run
`BH_WORKBENCH_URL=http://127.0.0.1:8768 node web/scripts/verify_browser_native.mjs --explore EPISODE_ID 20`.
It reports first/next board timings and detail bytes, checks desktop and phone
deep links, and saves screenshots under `reports/verification/`. It records normal
inspection exposure in that store but refuses non-inspection mutation requests.

Status polling reads a compact per-episode cache, not the full journal on every
request. Device, inode, size, modification time, or change time invalidates the
entry; concurrent readers share verification and changing journals are read
under the writer lock. The cache retains no observations or provider bodies.
Terminal journal facts override a lagging SQLite index, pending reservations
remain in costs, and unchanged polls append no duplicate exposure. Browser polls
never overlap, stop when hidden or disabled, and event-stream work stays off the
server event loop. Use `uv run bh review status --timing` for a bounded check.

Decision Explorer leads with **API spend (USD)**, refreshed by its existing live
poll, and live-status cards show the same accounting. Ordinary totals are episode-only;
restoration children lead with prior-attempt spending plus the current attempt,
with both amounts labeled separately. The current-attempt total
includes recorded response costs plus pending/unknown-usage reservations;
the breakdown labels both. Response costs are harness estimates and may retain
the reservation when usage is unavailable: this is not a provider invoice or
in-game cash. Terminal totals remain authoritative; missing historical detail
shows an unavailable breakdown rather than inventing zero spend. Explorer
marks paused/interrupted updates beside the last recorded total. No costs are
added to the blinded library or staged prospective review, and journals,
budget enforcement, and decision-download schemas are unchanged.

After WSL or service recreation, register the Windows session as described in
[Windows connection](game-interface.md#windows-connection) and reapply it when the
registered terminal/socket expires.
The operator-only `/api/operator/runtime` endpoint and `bh doctor` report safe
registration status, not game readiness or certification. The run form checks
this status and disables native launch until it is ready; synthetic runs remain
available. Use **Refresh connection** after registering.

## Review and continuation

The workbench records exposure before a reveal, keeps cursor movement explicit,
and appends annotation revisions. Prospective annotations are filtered to the
revealed decision boundary. Loopback and route isolation apply equally to
operator controls, including explicit budget continuation.
Explore and staged-review tokens use separate stores: an explore token cannot
advance a workbench cursor. Retrospective annotation lists use the explicitly
selected decision boundary without mutating the read-only explore cursor.
Staged review retains a separate high-water cursor. **Previous revealed decision**
and **Return to latest revealed** revisit only already-revealed information;
future decision IDs and unrevealed actions/consequences remain unavailable.
`POST /api/review/revisit` does not relax retrospective-only seek/detail access.

`bh summarize --episode-id EPISODE_ID --output summary.json
--markdown-output summary.md` writes a new public JSON decision ledger and an
optional ante-grouped Markdown recap. Reading the whole run records review
exposure; the command contacts no game or provider and refuses existing output
files. Recorded model notes remain claims, separate from observed transitions.

### Restore unfinished runs

Opening a stopped run checks recovery eligibility read-only. Completed games do
not advertise Restore; unavailable plans explain the next step with the technical
code in a disclosure. See [run recovery](run-recovery.md#restore-unfinished-runs)
for the Restore run flow, eligibility, API fields, immutable provenance and named
refusals.

### Explicit budget continuation

New model runs offer **Current limits**, **$10 total** and red, confirmed
**Uncapped**; a cost-stopped standalone root offers **Review cost override**. These
are per-run choices, never saved defaults or batch settings. See
[funding controls](run-recovery.md#funding-controls) for the $10-more rule, accounting,
Uncapped's reservation envelope and reconfirmation, preview eligibility, API and CLI consent.
